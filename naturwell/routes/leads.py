"""Leads, legacy campaigns and legacy drafts."""
from __future__ import annotations

import json
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, status
from ..auth import Permission, require_permission
from ..models import (
    Evidence,
    LeadInput,
)
from ..schemas import (
    CampaignCreate,
    CampaignResponse,
    DraftApproveRequest,
    DraftRejectRequest,
    DraftResponse,
    DraftUpdateRequest,
    LeadCreate,
    LeadResponse,
)
from ..services import (
    build_draft,
    score_lead,
)

from .. import api as _api
from ._shared import _authenticated_actor

router = APIRouter()


def _lead_row_to_dict(row: Any) -> dict[str, Any]:
    evidence = json.loads(row["evidence"]) if row["evidence"] else []
    website_langs = json.loads(row["website_languages"]) if row["website_languages"] else []
    rationale = json.loads(row["score_rationale"]) if row["score_rationale"] else []
    return {
        "id": row["id"],
        "company_name": row["company_name"],
        "website_url": row["website_url"],
        "website_key": row["website_key"],
        "market": row["market"],
        "sector": row["sector"],
        "contact_email": row["contact_email"],
        "contact_name": row["contact_name"],
        "website_languages": website_langs,
        "audience_language": row["audience_language"],
        "evidence": evidence,
        "score": row["score"],
        "score_rationale": rationale,
        "status": row["status"],
        "created_at": row["created_at"],
    }


def _draft_row_to_dict(row: Any) -> dict[str, Any]:
    subjects = json.loads(row["subjects"]) if row["subjects"] else []
    evidence = json.loads(row["evidence"]) if row["evidence"] else []
    lead_score = None
    lead_rationale: list[str] = []
    try:
        lead_row = _api.repo.get_lead(row["lead_id"])
        lead_score = lead_row["score"]
        if lead_row["score_rationale"]:
            lead_rationale = json.loads(lead_row["score_rationale"])
    except Exception:
        pass

    return {
        "id": row["id"],
        "lead_id": row["lead_id"],
        "campaign_id": row["campaign_id"],
        "language": row["language"],
        "subjects": subjects,
        "selected_subject": row["selected_subject"],
        "body": row["body"],
        "evidence": evidence,
        "status": row["status"],
        "score": lead_score,
        "score_rationale": lead_rationale,
        "approved_by": row["approved_by"],
        "approved_at": row["approved_at"],
        "rejection_reason": row["rejection_reason"],
        "created_at": row["created_at"],
    }


@router.post("/leads", status_code=status.HTTP_201_CREATED)
def create_lead(
    item: LeadCreate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.LEAD_MANAGE)),
) -> dict[str, str]:
    evidence_models = [
        Evidence(source_url=e.source_url, excerpt=e.excerpt, field=e.field)
        for e in item.evidence
    ]
    lead_input = LeadInput(
        company_name=item.company_name,
        website_url=item.website_url,
        market=item.market,
        sector=item.sector,
        contact_email=item.contact_email,
        contact_name=item.contact_name,
        website_languages=item.website_languages,
        audience_language=item.audience_language,
        evidence=evidence_models,
    )
    try:
        lead_id = _api.repo.add_lead(lead_input)
        return {"id": lead_id}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/leads", response_model=list[LeadResponse])
def list_leads(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = _api.repo.list_leads(limit=limit, offset=offset)
    return [_lead_row_to_dict(r) for r in rows]


@router.get("/leads/{lead_id}", response_model=LeadResponse)
def get_lead(
    lead_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = _api.repo.get_lead(lead_id)
        return _lead_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="LEAD_NOT_FOUND")


@router.post("/campaigns", status_code=status.HTTP_201_CREATED)
def create_campaign(
    item: CampaignCreate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> dict[str, str]:
    cid = _api.repo.add_campaign(name=item.name, market=item.market)
    return {"id": cid}


@router.get("/campaigns", response_model=list[CampaignResponse])
def list_campaigns(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = _api.repo.list_campaigns(limit=limit, offset=offset)
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "market": r["market"],
            "status": r["status"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


@router.get("/campaigns/{campaign_id}", response_model=CampaignResponse)
def get_campaign(
    campaign_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        r = _api.repo.get_campaign(campaign_id)
        return {
            "id": r["id"],
            "name": r["name"],
            "market": r["market"],
            "status": r["status"],
            "created_at": r["created_at"],
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


@router.post("/drafts/{lead_id}", response_model=DraftResponse, status_code=status.HTTP_201_CREATED)
def create_draft_endpoint(
    lead_id: str,
    campaign_id: str = Query(..., min_length=1),
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        lead = _api.repo.get_lead(lead_id)
        _api.repo.get_campaign(campaign_id)
        score, rationale = score_lead(lead)
        _api.repo.update_lead_score(lead_id, score, rationale)

        language, subjects, body, evidence = build_draft(lead, campaign_id)
        draft_id = _api.repo.create_draft(lead_id, campaign_id, language, subjects, body, evidence)
        draft_row = _api.repo.get_draft(draft_id)
        return _draft_row_to_dict(draft_row)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/drafts", response_model=list[DraftResponse])
def list_drafts(
    status_filter: str | None = Query(None, alias="status"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = _api.repo.list_drafts(status=status_filter, limit=limit, offset=offset)
    return [_draft_row_to_dict(r) for r in rows]


@router.get("/drafts/{draft_id}", response_model=DraftResponse)
def get_draft(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = _api.repo.get_draft(draft_id)
        return _draft_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")


@router.patch("/drafts/{draft_id}", response_model=DraftResponse)
def update_draft_endpoint(
    draft_id: str,
    item: DraftUpdateRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        _api.repo.update_draft(
            draft_id=draft_id,
            subjects=item.subjects,
            body=item.body,
            selected_subject=item.selected_subject,
        )
        row = _api.repo.get_draft(draft_id)
        return _draft_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/drafts/{draft_id}/approve")
def approve_draft_endpoint(
    draft_id: str,
    item: DraftApproveRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_APPROVE)),
) -> dict[str, str]:
    try:
        actor = _authenticated_actor(actor_info)
        _api.repo.approve_draft(draft_id, actor)
        return {"status": "approved", "approved_by": actor}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/drafts/{draft_id}/reject")
def reject_draft_endpoint(
    draft_id: str,
    item: DraftRejectRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, str]:
    try:
        actor = _authenticated_actor(actor_info)
        _api.repo.reject_draft(draft_id, actor, item.reason)
        return {"status": "rejected", "actor": actor}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/drafts/{draft_id}/send")
def send_draft_endpoint(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    # Retired: this legacy path skipped the kill switches, validation, approval
    # expiry and idempotency. Live sends go through POST /outreach/execution/execute.
    _api.repo.add_audit_event(
        action="legacy_send_rejected",
        entity_type="draft",
        entity_id=draft_id,
        actor=_authenticated_actor(actor_info),
        details={"reason": "LEGACY_SEND_ENDPOINT_RETIRED"},
    )
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="LEGACY_SEND_ENDPOINT_RETIRED: use POST /outreach/execution/execute",
    )
