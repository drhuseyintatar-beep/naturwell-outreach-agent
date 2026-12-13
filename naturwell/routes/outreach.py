"""Outreach campaigns, email drafts and AI draft generation."""
from __future__ import annotations

import json
from typing import Any
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Header, Query, status
from fastapi.responses import JSONResponse
from ..ai_providers import (
    AIGenerationRequest,
)
from ..ai_validation import validate_generated_draft
from ..auth import AuthorizationService, Permission, require_permission
from ..logging import (
    get_request_id,
)
from ..models import (
    AIGenerationRecord,
    OutreachCampaign,
)
from ..rate_limiter import enforce_rate_limit
from ..repository import now
from ..schemas import (
    AIGenerateRequest,
    AIGenerationRecordResponse,
    CampaignAIGenerateResponse,
    CampaignGenerateDraftsResponse,
    CampaignRecipientResponse,
    CampaignSimulateApprovedResponse,
    CampaignSummaryResponse,
    EmailDraftApproveRequest,
    EmailDraftRejectRequest,
    EmailDraftResponse,
    EmailDraftSimulateResponse,
    EmailDraftUpdateRequest,
    EmailDraftVersionResponse,
    OutreachCampaignCreate,
    OutreachCampaignResponse,
    OutreachCampaignStatusRequest,
    OutreachCampaignUpdate,
    ValidationResultResponse,
)
from ..services import (
    generate_campaign_drafts,
    revalidate_email_draft,
)

from .. import api as _api
from ._shared import _authenticated_actor, _extract_lead_evidence_list

router = APIRouter()


def _outreach_campaign_row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"],
        "market": row["market"],
        "language": row["language"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "created_by": row["created_by"],
        "approved_at": row["approved_at"],
        "approved_by": row["approved_by"],
        "execution_enabled": bool(row["execution_enabled"]) if "execution_enabled" in row.keys() else False,
        "send_kill_switch": bool(row["send_kill_switch"]) if "send_kill_switch" in row.keys() else True,
    }


def _campaign_recipient_row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "lead_id": row["lead_id"],
        "email": row["email"],
        "company_name": row["company_name"],
        "contact_name": row["contact_name"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_error": row["last_error"],
    }


def _email_draft_row_to_dict(row: Any) -> dict[str, Any]:
    variants = json.loads(row["subject_variants"]) if row["subject_variants"] else []
    context = json.loads(row["personalization_context"]) if row["personalization_context"] else {}
    issues = json.loads(row["validation_issues"]) if "validation_issues" in row.keys() and row["validation_issues"] else []
    return {
        "id": row["id"],
        "campaign_id": row["campaign_id"],
        "recipient_id": row["recipient_id"],
        "lead_id": row["lead_id"],
        "subject": row["subject"],
        "subject_variants": variants,
        "selected_subject": row["selected_subject"],
        "body_text": row["body_text"],
        "language": row["language"],
        "personalization_context": context,
        "status": row["status"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "approved_at": row["approved_at"],
        "approved_by": row["approved_by"],
        "approved_version": row["approved_version"] if "approved_version" in row.keys() else None,
        "approved_version_id": row["approved_version_id"] if "approved_version_id" in row.keys() else None,
        "request_id": row["request_id"] if "request_id" in row.keys() else None,
        "ai_generation_id": row["ai_generation_id"] if "ai_generation_id" in row.keys() else None,
        "validation_status": row["validation_status"] if "validation_status" in row.keys() else None,
        "validation_issues": issues,
        "rejected_at": row["rejected_at"],
        "rejected_by": row["rejected_by"],
        "rejection_reason": row["rejection_reason"],
    }


def _email_draft_version_row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "draft_id": row["draft_id"],
        "version": row["version"],
        "subject": row["subject"],
        "body_text": row["body_text"],
        "change_summary": row["change_summary"],
        "created_at": row["created_at"],
        "created_by": row["created_by"],
    }


@router.post("/outreach/campaigns", response_model=OutreachCampaignResponse, status_code=status.HTTP_201_CREATED)
def create_campaign_endpoint(
    payload: OutreachCampaignCreate,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> Any:
    if (payload.execution_enabled or not payload.send_kill_switch) and not AuthorizationService.can(
        actor_info, Permission.SYSTEM_ADMIN
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="FORBIDDEN: Modifying execution_enabled or send_kill_switch requires 'SYSTEM_ADMIN'",
        )

    endpoint_path = "/outreach/campaigns"
    if idempotency_key:
        cached = _api.idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    camp_id = str(uuid4())
    camp = OutreachCampaign(
        id=camp_id,
        name=payload.name.strip(),
        description=payload.description.strip() if payload.description else None,
        market=payload.market.strip().upper(),
        language=payload.language.strip().lower(),
        status="draft",
        created_by=actor_info.get("actor", "operator"),
        execution_enabled=payload.execution_enabled,
        send_kill_switch=payload.send_kill_switch,
    )
    try:
        _api.repo.create_outreach_campaign(camp, payload.lead_ids)
        row = _api.repo.get_outreach_campaign(camp_id)
        res_dict = _outreach_campaign_row_to_dict(row)
        if idempotency_key:
            req_hash = _api.idempotency_engine.compute_request_hash(payload.model_dump() if hasattr(payload, "model_dump") else payload.dict())
            _api.idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 201, res_dict)
        return res_dict
    except ValueError as e:
        err_msg = str(e)
        if "CANDIDATE_CANNOT_DIRECTLY_BECOME_RECIPIENT" in err_msg:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="CANDIDATE_CANNOT_DIRECTLY_BECOME_RECIPIENT")
        if "LEAD_NOT_FOUND" in err_msg:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=err_msg)
        if "DUPLICATE" in err_msg:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=err_msg)
        if "RECIPIENT_SUPPRESSED" in err_msg:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err_msg)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err_msg)


@router.get("/outreach/campaigns", response_model=list[OutreachCampaignResponse])
def list_campaigns_endpoint(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status: str | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = _api.repo.list_outreach_campaigns(limit=limit, offset=offset, status=status)
    return [_outreach_campaign_row_to_dict(r) for r in rows]


@router.get("/outreach/campaigns/{campaign_id}", response_model=OutreachCampaignResponse)
def get_campaign_endpoint(
    campaign_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = _api.repo.get_outreach_campaign(campaign_id)
        return _outreach_campaign_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


@router.patch("/outreach/campaigns/{campaign_id}", response_model=OutreachCampaignResponse)
def update_campaign_endpoint(
    campaign_id: str,
    payload: OutreachCampaignUpdate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> dict[str, Any]:
    if (payload.execution_enabled is not None or payload.send_kill_switch is not None) and not AuthorizationService.can(
        actor_info, Permission.SYSTEM_ADMIN
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="FORBIDDEN: Modifying execution_enabled or send_kill_switch requires 'SYSTEM_ADMIN'",
        )
    try:
        row = _api.repo.update_outreach_campaign(
            campaign_id=campaign_id,
            name=payload.name,
            description=payload.description,
            market=payload.market,
            language=payload.language,
            execution_enabled=payload.execution_enabled,
            send_kill_switch=payload.send_kill_switch,
            actor=actor_info.get("actor", "operator"),
        )
        return _outreach_campaign_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/outreach/campaigns/{campaign_id}/status", response_model=OutreachCampaignResponse)
def change_campaign_status_endpoint(
    campaign_id: str,
    payload: OutreachCampaignStatusRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> dict[str, Any]:
    if payload.status == "approved" and not AuthorizationService.can(actor_info, Permission.DRAFT_APPROVE):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="FORBIDDEN: Approving a campaign requires 'DRAFT_APPROVE'",
        )
    if payload.status == "running" and not AuthorizationService.can(actor_info, Permission.SYSTEM_ADMIN):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="FORBIDDEN: Activating campaign execution ('running') requires 'SYSTEM_ADMIN'",
        )
    try:
        actor = _authenticated_actor(actor_info)
        row = _api.repo.change_outreach_campaign_status(campaign_id, payload.status, actor)
        return _outreach_campaign_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/outreach/campaigns/{campaign_id}/summary", response_model=CampaignSummaryResponse)
def get_campaign_summary_endpoint(
    campaign_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        return _api.repo.get_outreach_campaign_summary(campaign_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


@router.get("/outreach/campaigns/{campaign_id}/recipients", response_model=list[CampaignRecipientResponse])
def list_campaign_recipients_endpoint(
    campaign_id: str,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status: str | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    try:
        rows = _api.repo.list_campaign_recipients(campaign_id, limit=limit, offset=offset, status=status)
        return [_campaign_recipient_row_to_dict(r) for r in rows]
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


@router.get("/outreach/campaigns/{campaign_id}/drafts", response_model=list[EmailDraftResponse])
def list_campaign_drafts_endpoint(
    campaign_id: str,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status: str | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    try:
        rows = _api.repo.list_email_drafts(campaign_id, limit=limit, offset=offset, status=status)
        return [_email_draft_row_to_dict(r) for r in rows]
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


@router.get("/outreach/drafts/{draft_id}", response_model=EmailDraftResponse)
def get_email_draft_endpoint(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = _api.repo.get_email_draft(draft_id)
        return _email_draft_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")


@router.patch("/outreach/drafts/{draft_id}", response_model=EmailDraftResponse)
def update_email_draft_endpoint(
    draft_id: str,
    payload: EmailDraftUpdateRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        row = _api.repo.update_email_draft(
            draft_id=draft_id,
            subject=payload.subject,
            selected_subject=payload.selected_subject,
            body_text=payload.body_text,
            change_summary=payload.change_summary,
            actor=_authenticated_actor(actor_info),
        )
        if row["validation_status"] == "pending":
            # Edited text must pass the hallucination guard again before it can be sent.
            revalidate_email_draft(_api.repo, draft_id)
            row = _api.repo.get_email_draft(draft_id)
        return _email_draft_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/outreach/drafts/{draft_id}/versions", response_model=list[EmailDraftVersionResponse])
def list_draft_versions_endpoint(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    try:
        rows = _api.repo.list_email_draft_versions(draft_id)
        return [_email_draft_version_row_to_dict(r) for r in rows]
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")


@router.post("/outreach/drafts/{draft_id}/approve", response_model=EmailDraftResponse)
def approve_email_draft_endpoint(
    draft_id: str,
    payload: EmailDraftApproveRequest | None = None,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_APPROVE)),
) -> Any:
    endpoint_path = f"/outreach/drafts/{draft_id}/approve"
    if idempotency_key:
        cached = _api.idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    try:
        actor = _authenticated_actor(actor_info)
        row = _api.repo.approve_email_draft(draft_id, actor)
        res_dict = _email_draft_row_to_dict(row)
        if idempotency_key:
            req_hash = _api.idempotency_engine.compute_request_hash({"draft_id": draft_id, "actor": actor})
            _api.idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 200, res_dict)
        return res_dict
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/outreach/drafts/{draft_id}/reject", response_model=EmailDraftResponse)
def reject_email_draft_endpoint(
    draft_id: str,
    payload: EmailDraftRejectRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        actor = _authenticated_actor(actor_info)
        reason = payload.reason if payload and payload.reason else "REJECTED_BY_OPERATOR"
        row = _api.repo.reject_email_draft(draft_id, actor, reason)
        return _email_draft_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/outreach/drafts/{draft_id}/simulate-send", response_model=EmailDraftSimulateResponse)
def simulate_send_draft_endpoint(
    draft_id: str,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.SIMULATE_SEND)),
) -> Any:
    endpoint_path = f"/outreach/drafts/{draft_id}/simulate-send"
    if idempotency_key:
        cached = _api.idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    actor_name = actor_info.get("actor", "operator")
    enforce_rate_limit(actor=actor_name, bucket="simulation", limit=_api.settings.rate_limit_simulation_per_minute, window_seconds=60)

    try:
        res = _api.repo.simulate_send_email_draft(draft_id, actor=actor_name)
        if idempotency_key:
            req_hash = _api.idempotency_engine.compute_request_hash({"draft_id": draft_id, "actor": actor_name})
            _api.idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 200, res)
        return res
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/outreach/campaigns/{campaign_id}/generate-drafts", response_model=CampaignGenerateDraftsResponse)
def generate_campaign_drafts_endpoint(
    campaign_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> dict[str, Any]:
    try:
        generated, processed = generate_campaign_drafts(_api.repo, campaign_id)
        return {
            "campaign_id": campaign_id,
            "drafts_generated_count": generated,
            "recipients_processed": processed,
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.post("/outreach/campaigns/{campaign_id}/simulate-approved", response_model=CampaignSimulateApprovedResponse)
def simulate_approved_campaign_drafts_endpoint(
    campaign_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SIMULATE_SEND)),
) -> dict[str, Any]:
    try:
        _api.repo.get_outreach_campaign(campaign_id)
        drafts = _api.repo.list_email_drafts(campaign_id, limit=200, status="approved")
        results: list[dict[str, Any]] = []
        for d in drafts:
            try:
                sim_res = _api.repo.simulate_send_email_draft(d["id"], actor=actor_info.get("actor", "operator"))
                results.append(sim_res)
            except Exception as e:
                results.append({"draft_id": d["id"], "error": str(e)})

        return {
            "campaign_id": campaign_id,
            "simulated_count": len([r for r in results if r.get("simulation")]),
            "results": results,
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


def _ai_generation_row_to_dict(row: Any) -> dict[str, Any]:
    variants = json.loads(row["subject_variants"]) if row["subject_variants"] else []
    context = json.loads(row["personalization_context"]) if row["personalization_context"] else {}
    evidence_refs = json.loads(row["evidence_references"]) if row["evidence_references"] else []
    issues = json.loads(row["validation_issues"]) if row["validation_issues"] else []
    return {
        "id": row["id"],
        "draft_id": row["draft_id"],
        "campaign_id": row["campaign_id"],
        "recipient_id": row["recipient_id"],
        "lead_id": row["lead_id"],
        "provider": row["provider"],
        "model": row["model"],
        "prompt_version": row["prompt_version"],
        "subject_variants": variants,
        "body_text": row["body_text"],
        "personalization_context": context,
        "evidence_references": evidence_refs,
        "confidence_score": row["confidence_score"],
        "validation_status": row["validation_status"],
        "validation_issues": issues,
        "status": row["status"],
        "error_message": row["error_message"],
        "generation_attempt_id": row["generation_attempt_id"] if "generation_attempt_id" in row.keys() else None,
        "request_id": row["request_id"] if "request_id" in row.keys() else None,
        "retry_count": row["retry_count"] if "retry_count" in row.keys() else 0,
        "started_at": row["started_at"] if "started_at" in row.keys() else None,
        "finished_at": row["finished_at"] if "finished_at" in row.keys() else None,
        "failure_code": row["failure_code"] if "failure_code" in row.keys() else None,
        "created_at": row["created_at"],
        "created_by": row["created_by"],
    }


@router.post("/outreach/drafts/{draft_id}/generate-ai", response_model=AIGenerationRecordResponse)
def generate_ai_draft_endpoint(
    draft_id: str,
    payload: AIGenerateRequest | None = None,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> Any:
    endpoint_path = f"/outreach/drafts/{draft_id}/generate-ai"
    if idempotency_key:
        cached = _api.idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    actor_name = actor_info.get("actor", "operator")
    enforce_rate_limit(actor=actor_name, bucket="ai", limit=_api.settings.rate_limit_ai_per_minute, window_seconds=60)

    try:
        draft = _api.repo.get_email_draft(draft_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    if draft["status"] in ("approved", "simulated"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"CANNOT_REGENERATE_FINALIZED_DRAFT: Draft status is {draft['status']}",
        )

    # Check generation rate limits
    gen_count = _api.repo.count_ai_generations_for_draft(draft_id)
    if gen_count >= _api.settings.max_ai_generations_per_draft:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"AI_GENERATION_LIMIT_EXCEEDED: Maximum of {_api.settings.max_ai_generations_per_draft} AI generations allowed per draft.",
        )

    campaign = _api.repo.get_outreach_campaign(draft["campaign_id"])
    recipient = _api.repo.get_campaign_recipient(draft["recipient_id"])
    lead = _api.repo.get_lead(draft["lead_id"])

    evidence_list = _extract_lead_evidence_list(lead)
    raw_rationale = lead["score_rationale"]
    if isinstance(raw_rationale, str):
        try:
            score_rationale = json.loads(raw_rationale)
        except Exception:
            score_rationale = []
    else:
        score_rationale = raw_rationale or []

    preferred_language = (
        payload.preferred_language
        if payload and payload.preferred_language
        else campaign["language"]
    )
    test_hallucination = payload.test_hallucination if payload else None

    # Construct generation request
    discovery_src = (
        lead["discovery_source"]
        if "discovery_source" in lead.keys() and lead["discovery_source"]
        else "web search"
    )
    gen_request = AIGenerationRequest(
        draft_id=draft_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        lead_id=draft["lead_id"],
        lead=lead,
        campaign=campaign,
        verified_evidence=evidence_list,
        search_context=f"Discovered via {discovery_src} targeting {lead['market']} healthcare partners",
        qualification_rationale=score_rationale,
        preferred_language=preferred_language,
        test_hallucination=test_hallucination,
    )

    started_at = now()
    attempt_id = str(uuid4())

    # Generate via AI Provider
    gen_result = _api.ai_provider.generate_outreach(gen_request)
    finished_at = now()

    # Persist updated draft content
    selected_subject = gen_result.subject_variants[0] if gen_result.subject_variants else draft["subject"]
    _api.repo.update_email_draft(
        draft_id=draft_id,
        subject=selected_subject,
        selected_subject=selected_subject,
        body_text=gen_result.body_text,
        change_summary=f"AI Generation ({gen_result.provider} - Prompt {gen_result.prompt_version})",
        actor=actor_name,
        force_new_version=True,
    )

    # Update subject_variants and personalization_context in drafts table
    conn = _api.repo._connection
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            UPDATE email_drafts
            SET subject_variants = ?, personalization_context = ?, validation_status = ?, validation_issues = ?
            WHERE id = ?
            """,
            (
                json.dumps(gen_result.subject_variants),
                json.dumps(gen_result.personalization_context),
                gen_result.validation_result.validation_status,
                json.dumps(gen_result.validation_result.issues),
                draft_id,
            ),
        )
        conn.commit()
    finally:
        cursor.close()

    # Create and persist AIGenerationRecord
    rec_id = str(uuid4())
    req_id = get_request_id()
    record = AIGenerationRecord(
        id=rec_id,
        draft_id=draft_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        lead_id=draft["lead_id"],
        provider=gen_result.provider,
        model=gen_result.model,
        prompt_version=gen_result.prompt_version,
        subject_variants=gen_result.subject_variants,
        body_text=gen_result.body_text,
        personalization_context=gen_result.personalization_context,
        evidence_references=gen_result.evidence_references,
        confidence_score=gen_result.confidence_score,
        validation_status=gen_result.validation_result.validation_status,
        validation_issues=gen_result.validation_result.issues,
        status=gen_result.status,
        error_message=gen_result.error_message,
        generation_attempt_id=attempt_id,
        request_id=req_id,
        started_at=started_at,
        finished_at=finished_at,
        created_by=actor_name,
    )
    _api.repo.create_ai_generation_record(record)
    saved_row = _api.repo.get_ai_generation_record(rec_id)
    res_dict = _ai_generation_row_to_dict(saved_row)

    if idempotency_key:
        req_hash = _api.idempotency_engine.compute_request_hash(payload.model_dump() if payload and hasattr(payload, "model_dump") else {})
        _api.idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 200, res_dict)

    return res_dict


@router.post("/outreach/drafts/{draft_id}/validate", response_model=ValidationResultResponse)
def validate_draft_endpoint(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        draft = _api.repo.get_email_draft(draft_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    campaign = _api.repo.get_outreach_campaign(draft["campaign_id"])
    lead = _api.repo.get_lead(draft["lead_id"])
    evidence_list = _extract_lead_evidence_list(lead)

    val_res = validate_generated_draft(
        subject=draft["subject"],
        body_text=draft["body_text"],
        verified_evidence=evidence_list,
        lead=lead,
        campaign=campaign,
    )

    _api.repo.update_email_draft_validation(draft_id, val_res.validation_status, val_res.issues)

    return {
        "is_valid": val_res.is_valid,
        "validation_status": val_res.validation_status,
        "issues": val_res.issues,
        "confidence_score": val_res.confidence_score,
    }


@router.get("/outreach/drafts/{draft_id}/generation", response_model=AIGenerationRecordResponse)
def get_draft_generation_endpoint(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        _api.repo.get_email_draft(draft_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    row = _api.repo.get_latest_ai_generation_for_draft(draft_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="NO_AI_GENERATION_FOR_DRAFT")
    return _ai_generation_row_to_dict(row)


@router.post("/outreach/campaigns/{campaign_id}/generate-ai", response_model=CampaignAIGenerateResponse)
def generate_campaign_ai_drafts_endpoint(
    campaign_id: str,
    payload: AIGenerateRequest | None = None,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> Any:
    endpoint_path = f"/outreach/campaigns/{campaign_id}/generate-ai"
    if idempotency_key:
        cached = _api.idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    actor_name = actor_info.get("actor", "operator")
    enforce_rate_limit(actor=actor_name, bucket="ai", limit=_api.settings.rate_limit_ai_per_minute, window_seconds=60)

    try:
        campaign = _api.repo.get_outreach_campaign(campaign_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")

    camp_gen_count = _api.repo.count_ai_generations_for_campaign(campaign_id)
    if camp_gen_count >= _api.settings.max_ai_generations_per_campaign:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"CAMPAIGN_AI_GENERATION_LIMIT_EXCEEDED: Maximum of {_api.settings.max_ai_generations_per_campaign} generations per campaign.",
        )

    drafts = _api.repo.list_email_drafts(campaign_id, limit=_api.settings.max_ai_generations_per_campaign)
    generated_records: list[dict[str, Any]] = []
    passed_count = 0
    issues_count = 0
    recipients_processed = 0

    for d in drafts:
        if d["status"] in ("approved", "simulated"):
            continue

        recipients_processed += 1
        try:
            gen_res = generate_ai_draft_endpoint(draft_id=d["id"], payload=payload, idempotency_key=None, actor_info=actor_info)
            if isinstance(gen_res, JSONResponse):
                import json
                gen_dict = json.loads(gen_res.body.decode())
            else:
                gen_dict = gen_res
            generated_records.append(gen_dict)
            if gen_dict.get("validation_status") == "passed":
                passed_count += 1
            else:
                issues_count += 1
        except Exception:
            issues_count += 1

    res_dict = {
        "campaign_id": campaign_id,
        "generated_count": len(generated_records),
        "recipients_processed": recipients_processed,
        "validated_passed_count": passed_count,
        "validated_issues_count": issues_count,
        "records": generated_records,
    }

    if idempotency_key:
        req_hash = _api.idempotency_engine.compute_request_hash(payload.model_dump() if payload and hasattr(payload, "model_dump") else {})
        _api.idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 200, res_dict)

    return res_dict
