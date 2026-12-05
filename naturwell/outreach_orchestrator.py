"""Production Outreach Orchestrator for Naturwell Outreach Agent.

Coordinates the deterministic pipeline:
Discovery -> Qualification -> Lead Prioritization -> Campaign Eligibility ->
Draft Generation -> AI Validation -> Human Approval Queue -> Controlled Send Stage.

All outbound sending remains hard-blocked by TEST_MODE and REQUIRE_HUMAN_APPROVAL.
"""
from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from .ai_providers import (
    AIGenerationRequest,
    get_ai_outreach_provider,
)
from .provider_gateway import (
    AIProviderGateway,
    ProviderException,
)
from .config import Settings
from .ai_validation import DeterministicHallucinationGuard
from .logging import get_request_id, logger
from .models import (
    AIGenerationRecord,
    CampaignRecipient,
    EmailDraft,
    Evidence,
    OutreachCampaign,
    OutreachOrchestrationRun,
    OutreachReviewQueueItem,
    ValidationResult,
)
from .repository import Repository


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


VALID_TRANSITIONS: dict[str, set[str]] = {
    "pending": {"running", "cancelled"},
    "running": {"completed", "partial", "failed", "cancelled"},
    "completed": set(),
    "partial": set(),
    "failed": set(),
    "cancelled": set(),
}

TERMINAL_STATES = {"completed", "partial", "failed", "cancelled"}


@dataclasses.dataclass(frozen=True)
class EligibilityResult:
    eligible: bool
    reason_codes: list[str] = dataclasses.field(default_factory=list)
    evidence: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class PriorityResult:
    score: int
    band: str  # A, B, C, D
    reasons: list[str] = dataclasses.field(default_factory=list)


class OutreachEligibilityEngine:
    """Deterministic eligibility evaluator for Outreach campaigns."""

    @staticmethod
    def is_valid_email(email: str | None) -> bool:
        if not email:
            return False
        email_str = email.strip()
        pattern = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
        return bool(re.match(pattern, email_str))

    @classmethod
    def evaluate(
        cls,
        lead: dict[str, Any],
        campaign: dict[str, Any] | None = None,
        repo: Repository | None = None,
    ) -> EligibilityResult:
        reasons: list[str] = []

        # 1. Valid Lead object check
        lead_id = lead.get("id")
        if not lead_id or not lead.get("company_name"):
            reasons.append("INVALID_LEAD_DATA")
            return EligibilityResult(eligible=False, reason_codes=reasons)

        # 2. Website Normalization Check
        raw_url = lead.get("website_url") or ""
        website_key = Repository.website_key(raw_url)
        if not website_key:
            reasons.append("INVALID_WEBSITE_URL")

        # 3. Email Validation
        contact_email = lead.get("contact_email")
        if not cls.is_valid_email(contact_email):
            reasons.append("INVALID_CONTACT_EMAIL")

        # 4. Suppression check
        if repo and contact_email:
            try:
                if repo.is_suppressed(contact_email):
                    reasons.append("RECIPIENT_SUPPRESSED")
            except sqlite3.Error as db_err:
                logger.error(
                    event="eligibility_suppression_check_failed",
                    component="outreach_orchestrator",
                    action="check_suppression",
                    entity_type="lead",
                    entity_id=str(lead_id),
                    details={"error_type": type(db_err).__name__},
                )
                raise

        # 5. Duplicate in active campaign check
        if repo and campaign and contact_email:
            campaign_id = campaign.get("id")
            if campaign_id:
                try:
                    existing_rec = repo.get_campaign_recipient_by_email(campaign_id, contact_email)
                    if existing_rec:
                        reasons.append("DUPLICATE_CAMPAIGN_RECIPIENT")
                except sqlite3.Error as db_err:
                    logger.error(
                        event="eligibility_duplicate_check_failed",
                        component="outreach_orchestrator",
                        action="check_duplicate_recipient",
                        entity_type="campaign",
                        entity_id=str(campaign_id),
                        details={"error_type": type(db_err).__name__},
                    )
                    raise

        # 6. Evidence presence check
        raw_evidence = lead.get("evidence")
        evidence_items: list[Any] = []
        if isinstance(raw_evidence, str):
            try:
                evidence_items = json.loads(raw_evidence)
            except Exception:
                evidence_items = []
        elif isinstance(raw_evidence, list):
            evidence_items = raw_evidence

        if not evidence_items:
            reasons.append("MISSING_EVIDENCE")

        # 7. Qualification status check
        status = (lead.get("status") or "").lower()
        score = lead.get("score")
        score_val = int(score) if score is not None else 0
        if status in {"rejected", "disqualified"}:
            reasons.append("LEAD_REJECTED")
        elif status not in {"qualified", "promoted", "active", "lead"} and score_val < 50:
            reasons.append("LOW_QUALIFICATION_SCORE")

        eligible = len(reasons) == 0
        return EligibilityResult(
            eligible=eligible,
            reason_codes=reasons,
            evidence={"evidence_count": len(evidence_items), "website_key": website_key},
        )


class LeadPriorityEngine:
    """Deterministic Lead Priority Scoring and Band Assignment."""

    HEALTHCARE_KEYWORDS = {
        "reha", "klinik", "clinic", "hospital", "healthcare", "gesundheit",
        "medical", "patient", "tourism", "spa", "kur", "therapy", "therapie",
    }

    @classmethod
    def calculate_priority(cls, lead: dict[str, Any]) -> PriorityResult:
        score = 0
        reasons: list[str] = []

        # 1. Base qualification score (0-100 mapped to 0-40)
        raw_score = lead.get("score")
        lead_score = max(0, min(100, int(raw_score))) if raw_score is not None else 50
        base_pts = int(lead_score * 0.40)
        score += base_pts
        reasons.append(f"base_qualification_score:{base_pts}")

        # 2. Evidence completeness (up to +20 pts)
        raw_evidence = lead.get("evidence")
        evidence_items = []
        if isinstance(raw_evidence, str):
            try:
                evidence_items = json.loads(raw_evidence)
            except Exception:
                evidence_items = []
        elif isinstance(raw_evidence, list):
            evidence_items = raw_evidence

        if len(evidence_items) >= 3:
            score += 20
            reasons.append("rich_evidence_3plus:20")
        elif len(evidence_items) >= 1:
            score += 10
            reasons.append("evidence_present:10")

        # 3. Healthcare & Medical Tourism relevance (up to +15 pts)
        sector = (lead.get("sector") or "").lower()
        company = (lead.get("company_name") or "").lower()
        matched_kw = [kw for kw in cls.HEALTHCARE_KEYWORDS if kw in sector or kw in company]
        if matched_kw:
            score += 15
            reasons.append(f"healthcare_relevance:{15}({','.join(matched_kw[:3])})")

        # 4. Target market relevance: Germany DE (+10 pts)
        market = (lead.get("market") or "").upper()
        if market == "DE":
            score += 10
            reasons.append("market_de:10")

        # 5. Contact person completeness (+10 pts)
        contact_name = lead.get("contact_name")
        if contact_name and str(contact_name).strip():
            score += 10
            reasons.append("contact_name_available:10")

        # 6. Website Impressum completeness (+5 pts)
        raw_url = lead.get("website_url") or ""
        if Repository.website_key(raw_url):
            score += 5
            reasons.append("website_key_verified:5")

        final_score = max(0, min(100, score))

        if final_score >= 80:
            band = "A"
        elif final_score >= 60:
            band = "B"
        elif final_score >= 40:
            band = "C"
        else:
            band = "D"

        return PriorityResult(score=final_score, band=band, reasons=reasons)


class OutreachOrchestrator:
    """Production Outreach Orchestrator coordinating the end-to-end pipeline."""

    def __init__(
        self,
        repository: Repository,
        ai_service: AIProviderGateway | None = None,
    ) -> None:
        self.repo = repository
        self.ai_service = ai_service or get_ai_outreach_provider(Settings.from_environment(), self.repo)
        self.guard = DeterministicHallucinationGuard()

    def validate_transition(self, current_status: str, next_status: str) -> None:
        if current_status in TERMINAL_STATES:
            raise ValueError(f"INVALID_STATE_TRANSITION: Cannot transition from terminal state '{current_status}'.")
        allowed = VALID_TRANSITIONS.get(current_status, set())
        if next_status not in allowed:
            raise ValueError(
                f"INVALID_STATE_TRANSITION: Cannot transition from '{current_status}' to '{next_status}'."
            )

    def orchestrate(
        self,
        campaign_id: str | None = None,
        lead_ids: list[str] | None = None,
        is_dry_run: bool = False,
        actor: str = "orchestrator",
        generate_ai_drafts: bool = True,
        max_items: int = 50,
    ) -> OutreachOrchestrationRun:
        clean_campaign_id = (campaign_id or "").strip()
        if not clean_campaign_id:
            raise ValueError("CAMPAIGN_ID_REQUIRED: A valid campaign_id is required for outreach orchestration.")

        campaign_row = self.repo.get_outreach_campaign(clean_campaign_id)
        campaign_dict: dict[str, Any] = dict(campaign_row)
        campaign_id = clean_campaign_id

        run_id = str(uuid4())
        started_at = now()
        start_ts = time.time()
        req_id = get_request_id()

        initial_run = OutreachOrchestrationRun(
            id=run_id,
            status="pending",
            campaign_id=campaign_id,
            is_dry_run=is_dry_run,
            started_at=started_at,
            actor=actor,
            request_id=req_id,
            created_at=started_at,
        )
        if not is_dry_run:
            self.repo.create_orchestration_run(initial_run)

        # Transition pending -> running
        self.validate_transition("pending", "running")
        current_run = dataclasses.replace(initial_run, status="running")
        if not is_dry_run:
            self.repo.update_orchestration_run(current_run)

        metrics: dict[str, Any] = {
            "discovery_candidates_seen": 0,
            "qualified_candidates": 0,
            "rejected_candidates": 0,
            "leads_created": 0,
            "leads_skipped": 0,
            "campaigns_created": 0,
            "recipients_created": 0,
            "drafts_created": 0,
            "drafts_generated_by_ai": 0,
            "drafts_validation_failed": 0,
            "drafts_waiting_human_review": 0,
            "suppressed_recipients": 0,
            "duplicate_recipients": 0,
            "provider_errors": 0,
            "rate_limit_events": 0,
            "cost_estimate": 0.0,
            "duration_ms": 0,
        }

        # Retrieve target leads
        target_leads: list[dict[str, Any]] = []
        if lead_ids:
            for lid in lead_ids[:max_items]:
                try:
                    lrow = self.repo.get_lead(lid)
                    if lrow:
                        target_leads.append(dict(lrow))
                except KeyError:
                    logger.warning(
                        event="orchestrator_lead_not_found",
                        component="outreach_orchestrator",
                        action="load_lead",
                        entity_type="lead",
                        entity_id=lid,
                    )
                    metrics["leads_skipped"] += 1
        else:
            try:
                all_leads = self.repo.list_leads(limit=max_items)
                target_leads = [dict(l) for l in all_leads]
            except sqlite3.Error as db_err:
                logger.error(
                    event="orchestrator_list_leads_failed",
                    component="outreach_orchestrator",
                    action="list_leads",
                    entity_type="lead",
                    details={"error_type": type(db_err).__name__},
                )
                target_leads = []

        metrics["discovery_candidates_seen"] = len(target_leads)

        has_partial_errors = False

        for lead in target_leads:
            lead_id = lead["id"]
            email = lead.get("contact_email")

            # 1. Multi-Stage Suppression Check
            if email and self.repo.is_suppressed(email):
                metrics["suppressed_recipients"] += 1
                metrics["leads_skipped"] += 1
                continue

            # 2. Eligibility Evaluation
            elig = OutreachEligibilityEngine.evaluate(lead, campaign_dict, self.repo)
            if not elig.eligible:
                if "DUPLICATE_CAMPAIGN_RECIPIENT" in elig.reason_codes:
                    metrics["duplicate_recipients"] += 1
                metrics["leads_skipped"] += 1
                continue

            # 3. Priority Scoring
            pri = LeadPriorityEngine.calculate_priority(lead)

            if is_dry_run:
                # Dry run simulation only: no DB writes, no AI calls, no SMTP
                metrics["recipients_created"] += 1
                metrics["drafts_created"] += 1
                if generate_ai_drafts:
                    metrics["drafts_generated_by_ai"] += 1
                    metrics["drafts_waiting_human_review"] += 1
                    metrics["cost_estimate"] += 0.0003
                continue

            # Real Orchestration Mode:
            recipient_id: str | None = None
            if campaign_id:
                try:
                    rec_id = str(uuid4())
                    recipient_obj = CampaignRecipient(
                        id=rec_id,
                        campaign_id=campaign_id,
                        lead_id=lead_id,
                        email=email or "",
                        company_name=lead.get("company_name", ""),
                        contact_name=lead.get("contact_name"),
                        status="queued",
                    )
                    recipient_id = self.repo.add_campaign_recipient(recipient_obj)
                    metrics["recipients_created"] += 1
                except ValueError as ve:
                    if "DUPLICATE" in str(ve):
                        metrics["duplicate_recipients"] += 1
                        continue
                    if "SUPPRESSED" in str(ve):
                        metrics["suppressed_recipients"] += 1
                        continue
                    metrics["leads_skipped"] += 1
                    continue
                except sqlite3.IntegrityError:
                    metrics["duplicate_recipients"] += 1
                    logger.info(
                        event="orchestrator_duplicate_recipient_skipped",
                        component="outreach_orchestrator",
                        action="add_campaign_recipient",
                        entity_type="lead",
                        entity_id=lead_id,
                        details={"campaign_id": campaign_id},
                    )
                    continue
                except (KeyError, sqlite3.Error) as db_err:
                    has_partial_errors = True
                    metrics["leads_skipped"] += 1
                    logger.error(
                        event="orchestrator_recipient_creation_failed",
                        component="outreach_orchestrator",
                        action="add_campaign_recipient",
                        entity_type="lead",
                        entity_id=lead_id,
                        details={"campaign_id": campaign_id, "error_type": type(db_err).__name__},
                    )
                    continue
            else:
                recipient_id = str(uuid4())

            # Check / Create Email Draft
            draft_id: str | None = None
            existing_draft = None
            if campaign_id and recipient_id:
                try:
                    existing_draft = self.repo.get_email_draft_by_recipient(recipient_id)
                except sqlite3.Error as db_err:
                    logger.error(
                        event="orchestrator_draft_lookup_failed",
                        component="outreach_orchestrator",
                        action="get_email_draft_by_recipient",
                        entity_type="campaign_recipient",
                        entity_id=recipient_id,
                        details={"error_type": type(db_err).__name__},
                    )
                    existing_draft = None

            if existing_draft:
                draft_id = existing_draft["id"]
            else:
                if campaign_id and recipient_id:
                    try:
                        dr_id = str(uuid4())
                        draft_obj = EmailDraft(
                            id=dr_id,
                            campaign_id=campaign_id,
                            recipient_id=recipient_id,
                            lead_id=lead_id,
                            subject="Outreach Inquiry",
                            body_text="",
                            language=lead.get("audience_language") or (campaign_dict.get("language", "de") if campaign_dict else "de"),
                            status="generated",
                        )
                        self.repo.create_email_draft(draft_obj)
                        draft_id = dr_id
                        metrics["drafts_created"] += 1
                    except (KeyError, ValueError, sqlite3.Error) as draft_err:
                        has_partial_errors = True
                        logger.error(
                            event="orchestrator_draft_creation_failed",
                            component="outreach_orchestrator",
                            action="create_email_draft",
                            entity_type="lead",
                            entity_id=lead_id,
                            details={"campaign_id": campaign_id, "error_type": type(draft_err).__name__},
                        )
                        continue

            if not draft_id:
                continue

            # AI Generation & Hallucination Guard
            val_status = "passed"
            val_issues: list[str] = []

            if generate_ai_drafts:
                try:
                    evidence_list: list[Evidence] = []
                    raw_ev = lead.get("evidence", [])
                    if isinstance(raw_ev, str):
                        try:
                            raw_ev = json.loads(raw_ev)
                        except Exception:
                            raw_ev = []
                    for e in raw_ev or []:
                        if isinstance(e, dict):
                            evidence_list.append(
                                Evidence(
                                    source_url=e.get("source_url") or e.get("url") or "",
                                    excerpt=e.get("excerpt") or e.get("snippet") or "",
                                    field=e.get("field") or "service",
                                )
                            )

                    raw_rationale = lead.get("score_rationale", [])
                    if isinstance(raw_rationale, str):
                        try:
                            score_rat = json.loads(raw_rationale)
                        except Exception:
                            score_rat = []
                    else:
                        score_rat = raw_rationale or []

                    gen_req = AIGenerationRequest(
                        draft_id=draft_id,
                        campaign_id=campaign_id or "default",
                        recipient_id=recipient_id,
                        lead_id=lead_id,
                        lead=lead,
                        campaign=campaign_dict or {},
                        verified_evidence=evidence_list,
                        search_context=f"Orchestrated outreach for {lead.get('company_name')}",
                        qualification_rationale=score_rat,
                        preferred_language=lead.get("audience_language") or "de",
                    )
                    gen_res = self.ai_service.generate_outreach(gen_req)
                    metrics["drafts_generated_by_ai"] += 1
                    metrics["cost_estimate"] += 0.0003

                    if gen_res.validation_result.is_valid:
                        selected_sub = gen_res.subject_variants[0] if gen_res.subject_variants else "Outreach"
                        self.repo.update_email_draft(
                            draft_id=draft_id,
                            subject=selected_sub,
                            selected_subject=selected_sub,
                            body_text=gen_res.body_text,
                            change_summary="AI Orchestrator Generation",
                            actor=actor,
                            force_new_version=True,
                        )
                        metrics["drafts_waiting_human_review"] += 1
                    else:
                        val_status = "validation_failed"
                        val_issues = gen_res.validation_result.issues
                        metrics["drafts_validation_failed"] += 1
                        has_partial_errors = True
                except ProviderException as pe:
                    metrics["provider_errors"] += 1
                    has_partial_errors = True
                    val_status = "error"
                    val_issues = [pe.sanitized_message]
                except Exception as exc:
                    metrics["provider_errors"] += 1
                    has_partial_errors = True
                    val_status = "error"
                    val_issues = [str(exc)]
                # Record the guard's verdict on the draft itself; live execution
                # reads it from there, not from the review queue.
                self.repo.update_email_draft_validation(draft_id, val_status, list(val_issues))
            else:
                # No generation ran: the queue must mirror the draft's real status
                # instead of assuming it passed.
                current = self.repo.get_email_draft(draft_id)
                val_status = current["validation_status"] or "pending"

            # Insert / Update Human Review Queue Item
            review_item = OutreachReviewQueueItem(
                id=str(uuid4()),
                draft_id=draft_id,
                campaign_id=campaign_id or "default",
                recipient_id=recipient_id,
                lead_id=lead_id,
                priority_score=pri.score,
                priority_band=pri.band,
                status="pending_review" if val_status == "passed" else "validation_failed",
                validation_status=val_status,
                validation_issues=val_issues,
                created_at=now(),
                updated_at=now(),
            )
            self.repo.create_review_queue_item(review_item)

        duration_ms = int((time.time() - start_ts) * 1000)
        metrics["duration_ms"] = duration_ms

        final_status = "partial" if has_partial_errors else "completed"
        self.validate_transition("running", final_status)

        finished_run = dataclasses.replace(
            current_run,
            status=final_status,
            finished_at=now(),
            duration_ms=duration_ms,
            metrics=metrics,
        )
        if not is_dry_run:
            self.repo.update_orchestration_run(finished_run)
            self.repo.add_audit_event(
                action="outreach_orchestration_completed",
                entity_type="orchestration_run",
                entity_id=run_id,
                actor=actor,
                details=json.dumps({
                    "status": final_status,
                    "is_dry_run": is_dry_run,
                    "metrics": metrics,
                    "duration_ms": duration_ms,
                }),
                request_id=req_id,
            )

        return finished_run
