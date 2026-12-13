"""Leads, legacy campaigns, suppressions and legacy drafts.

Mixin of naturwell.repository.Repository; relies on its connection helpers
(_write, _fetchone, _fetchall, _connection, audit).
"""
from __future__ import annotations

import json
import sqlite3
from uuid import uuid4

from ..models import Evidence, LeadInput
from .common import now


class LeadsMixin:

    # --- Leads ---
    def add_lead(self, lead: LeadInput) -> str:
        normalized_email = self.normalize_email(lead.contact_email)
        if normalized_email and self.is_suppressed(normalized_email):
            raise ValueError("SUPPRESSED_RECIPIENT")

        norm_key = self.website_key(lead.website_url)
        if not norm_key:
            raise ValueError("INVALID_WEBSITE_URL")

        lead_id = str(uuid4())
        try:
            self._write(
                """
                INSERT INTO leads (
                    id, company_name, website_url, website_key, market, sector,
                    contact_email, contact_name, website_languages, audience_language,
                    evidence, score, score_rationale, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'new', ?)
                """,
                (
                    lead_id,
                    lead.company_name.strip(),
                    lead.website_url.strip(),
                    norm_key,
                    lead.market.strip().upper(),
                    lead.sector.strip(),
                    normalized_email,
                    lead.contact_name.strip() if lead.contact_name else None,
                    json.dumps(lead.website_languages),
                    lead.audience_language.strip().lower() if lead.audience_language else None,
                    json.dumps([e.__dict__ for e in lead.evidence]),
                    now(),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("DUPLICATE_LEAD") from exc

        self.audit(
            "lead_created",
            "lead",
            lead_id,
            actor="system",
            company_name=lead.company_name,
            market=lead.market,
            evidence_count=len(lead.evidence),
        )
        return lead_id

    def get_lead(self, lead_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM leads WHERE id=?", (lead_id,))
        if not row:
            raise KeyError("LEAD_NOT_FOUND")
        return row

    def list_leads(self, limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall("SELECT * FROM leads ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset))

    def update_lead_score(self, lead_id: str, score: int, rationale: list[str]) -> None:
        self.get_lead(lead_id)
        self._write(
            "UPDATE leads SET score=?, score_rationale=? WHERE id=?",
            (score, json.dumps(rationale), lead_id),
        )

    # --- Campaigns ---
    def add_campaign(self, name: str, market: str = "DE") -> str:
        cid = str(uuid4())
        self._write(
            "INSERT INTO campaigns VALUES (?, ?, ?, 'draft', ?)",
            (cid, name.strip(), market.strip().upper(), now()),
        )
        self.audit("campaign_created", "campaign", cid, actor="operator", name=name, market=market)
        return cid

    def get_campaign(self, campaign_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        if not row:
            raise KeyError("CAMPAIGN_NOT_FOUND")
        return row

    def list_campaigns(self, limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall("SELECT * FROM campaigns ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset))

    # --- Suppressions ---
    def add_suppression(self, email: str, reason: str = "opt_out", actor: str = "operator") -> None:
        norm = self.normalize_email(email)
        if not norm:
            raise ValueError("INVALID_EMAIL")
        self._write("INSERT OR REPLACE INTO suppressions VALUES (?, ?, ?)", (norm, reason, now()))
        self.audit("suppressed", "recipient", norm, actor, reason=reason)

    def remove_suppression(self, email: str, actor: str = "operator") -> bool:
        norm = self.normalize_email(email)
        if not norm or not self.is_suppressed(norm):
            return False
        self._write("DELETE FROM suppressions WHERE email=?", (norm,))
        self.audit("suppression_removed", "recipient", norm, actor)
        return True

    def is_suppressed(self, email: str | None) -> bool:
        norm = self.normalize_email(email)
        if not norm:
            return False
        return bool(self._fetchone("SELECT 1 FROM suppressions WHERE email=?", (norm,)))

    def list_suppressions(self, limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
        return self._fetchall("SELECT * FROM suppressions ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset))

    # --- Drafts ---
    def create_draft(
        self,
        lead_id: str,
        campaign_id: str,
        language: str,
        subjects: list[str],
        body: str,
        evidence: list[Evidence],
    ) -> str:
        did = str(uuid4())
        default_selected_subject = subjects[0] if subjects else ""
        self._write(
            "INSERT INTO drafts VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', NULL, NULL, NULL, ?)",
            (
                did,
                lead_id,
                campaign_id,
                language,
                json.dumps(subjects),
                default_selected_subject,
                body,
                json.dumps([e.__dict__ for e in evidence]),
                now(),
            ),
        )
        self.audit(
            "draft_created",
            "draft",
            did,
            actor="system",
            lead_id=lead_id,
            campaign_id=campaign_id,
            language=language,
            subject_count=len(subjects),
        )
        return did

    def get_draft(self, draft_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM drafts WHERE id=?", (draft_id,))
        if not row:
            raise KeyError("DRAFT_NOT_FOUND")
        return row

    def list_drafts(self, status: str | None = None, limit: int = 100, offset: int = 0) -> list[sqlite3.Row]:
        if status:
            return self._fetchall(
                "SELECT * FROM drafts WHERE status=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (status, limit, offset),
            )
        return self._fetchall(
            "SELECT * FROM drafts ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )

    def update_draft(
        self,
        draft_id: str,
        subjects: list[str] | None = None,
        body: str | None = None,
        selected_subject: str | None = None,
        actor: str = "operator",
    ) -> None:
        draft = self.get_draft(draft_id)
        if draft["status"] not in {"draft", "rejected"}:
            raise ValueError("CANNOT_EDIT_APPROVED_OR_SENT_DRAFT")

        new_subjects = json.dumps(subjects) if subjects is not None else draft["subjects"]
        new_body = body if body is not None else draft["body"]
        new_selected = selected_subject if selected_subject is not None else draft["selected_subject"]

        self._write(
            "UPDATE drafts SET subjects=?, body=?, selected_subject=?, status='draft', approved_by=NULL, approved_at=NULL WHERE id=?",
            (new_subjects, new_body, new_selected, draft_id),
        )
        self.audit("draft_updated", "draft", draft_id, actor, selected_subject=new_selected)

    def approve_draft(self, draft_id: str, actor: str) -> None:
        if not actor or not actor.strip():
            raise ValueError("ACTOR_REQUIRED")
        draft = self.get_draft(draft_id)
        if draft["status"] == "sent":
            raise ValueError("DRAFT_ALREADY_SENT")
        self._write(
            "UPDATE drafts SET status='approved', approved_by=?, approved_at=?, rejection_reason=NULL WHERE id=?",
            (actor.strip(), now(), draft_id),
        )
        self.audit("draft_approved", "draft", draft_id, actor.strip())

    def reject_draft(self, draft_id: str, actor: str, reason: str | None = None) -> None:
        if not actor or not actor.strip():
            raise ValueError("ACTOR_REQUIRED")
        draft = self.get_draft(draft_id)
        if draft["status"] == "sent":
            raise ValueError("CANNOT_REJECT_SENT_DRAFT")
        self._write(
            "UPDATE drafts SET status='rejected', approved_by=NULL, approved_at=NULL, rejection_reason=? WHERE id=?",
            (reason.strip() if reason else None, draft_id),
        )
        self.audit("draft_rejected", "draft", draft_id, actor.strip(), reason=reason)
