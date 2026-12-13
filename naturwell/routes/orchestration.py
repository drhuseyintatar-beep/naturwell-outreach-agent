"""Outreach orchestration runs and the human review queue."""
from __future__ import annotations

import json
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from ..auth import Permission, require_permission
from ..repository import now
from ..schemas import (
    OrchestrationDryRunRequest,
    OrchestrationDryRunResponse,
    OrchestrationRunResponse,
    OrchestrationRunsListResponse,
    OrchestrationTriggerRequest,
    ReviewQueueDecisionRequest,
    ReviewQueueItemResponse,
    ReviewQueueListResponse,
)

from .. import api as _api

router = APIRouter()


@router.post("/outreach/orchestrate/dry-run", response_model=OrchestrationDryRunResponse)
def outreach_orchestrate_dry_run(
    payload: OrchestrationDryRunRequest,
    request: Request,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> OrchestrationDryRunResponse:
    actor = actor_info.get("actor", "operator")
    try:
        run = _api.outreach_orchestrator.orchestrate(
            campaign_id=payload.campaign_id,
            lead_ids=payload.lead_ids if payload.lead_ids else None,
            is_dry_run=True,
            actor=actor,
            generate_ai_drafts=payload.generate_mock_drafts,
            max_items=payload.max_items,
        )
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except KeyError as ke:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(ke.args[0] if ke.args else ke))

    metrics = run.metrics or {}
    return OrchestrationDryRunResponse(
        status=run.status,
        is_dry_run=True,
        metrics=metrics,
        eligible_leads_count=metrics.get("recipients_created", 0),
        skipped_leads_count=metrics.get("leads_skipped", 0),
        estimated_cost=metrics.get("cost_estimate", 0.0),
        preview=[],
        timestamp=now(),
    )


@router.post("/outreach/orchestrate", response_model=OrchestrationRunResponse)
def outreach_orchestrate(
    payload: OrchestrationTriggerRequest,
    request: Request,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> OrchestrationRunResponse:
    actor = actor_info.get("actor", "operator")
    try:
        run = _api.outreach_orchestrator.orchestrate(
            campaign_id=payload.campaign_id,
            lead_ids=payload.lead_ids if payload.lead_ids else None,
            is_dry_run=False,
            actor=actor,
            generate_ai_drafts=payload.generate_ai_drafts,
            max_items=payload.max_items,
        )
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except KeyError as ke:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(ke.args[0] if ke.args else ke))

    return OrchestrationRunResponse(
        id=run.id,
        status=run.status,
        campaign_id=run.campaign_id,
        is_dry_run=run.is_dry_run,
        started_at=run.started_at,
        finished_at=run.finished_at,
        duration_ms=run.duration_ms,
        metrics=run.metrics,
        error_summary=run.error_summary,
        actor=run.actor,
        request_id=run.request_id,
        created_at=run.created_at,
    )


@router.get("/outreach/orchestrate/runs", response_model=OrchestrationRunsListResponse)
def list_orchestration_runs(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> OrchestrationRunsListResponse:
    rows = _api.repo.list_orchestration_runs(limit=limit, offset=offset)
    runs: list[OrchestrationRunResponse] = []
    for r in rows:
        d = dict(r)
        met = d.get("metrics", "{}")
        metrics_dict = json.loads(met) if isinstance(met, str) else (met or {})
        runs.append(
            OrchestrationRunResponse(
                id=d["id"],
                status=d["status"],
                campaign_id=d.get("campaign_id"),
                is_dry_run=bool(d.get("is_dry_run", 0)),
                started_at=d.get("started_at"),
                finished_at=d.get("finished_at"),
                duration_ms=d.get("duration_ms", 0),
                metrics=metrics_dict,
                error_summary=d.get("error_summary"),
                actor=d.get("actor", "orchestrator"),
                request_id=d.get("request_id"),
                created_at=d.get("created_at"),
            )
        )
    return OrchestrationRunsListResponse(runs=runs, count=len(runs))


@router.get("/outreach/orchestrate/runs/{run_id}", response_model=OrchestrationRunResponse)
def get_orchestration_run(
    run_id: str,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> OrchestrationRunResponse:
    try:
        row = _api.repo.get_orchestration_run(run_id)
        d = dict(row)
        met = d.get("metrics", "{}")
        metrics_dict = json.loads(met) if isinstance(met, str) else (met or {})
        return OrchestrationRunResponse(
            id=d["id"],
            status=d["status"],
            campaign_id=d.get("campaign_id"),
            is_dry_run=bool(d.get("is_dry_run", 0)),
            started_at=d.get("started_at"),
            finished_at=d.get("finished_at"),
            duration_ms=d.get("duration_ms", 0),
            metrics=metrics_dict,
            error_summary=d.get("error_summary"),
            actor=d.get("actor", "orchestrator"),
            request_id=d.get("request_id"),
            created_at=d.get("created_at"),
        )
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ORCHESTRATION_RUN_NOT_FOUND")


@router.get("/outreach/review-queue", response_model=ReviewQueueListResponse)
def list_review_queue(
    status_filter: str | None = Query(None, alias="status"),
    campaign_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> ReviewQueueListResponse:
    rows = _api.repo.list_review_queue_items(status=status_filter, campaign_id=campaign_id, limit=limit, offset=offset)
    items: list[ReviewQueueItemResponse] = []
    for r in rows:
        d = dict(r)
        v_issues = d.get("validation_issues", "[]")
        issues_list = json.loads(v_issues) if isinstance(v_issues, str) else (v_issues or [])
        items.append(
            ReviewQueueItemResponse(
                id=d["id"],
                draft_id=d["draft_id"],
                campaign_id=d["campaign_id"],
                recipient_id=d["recipient_id"],
                lead_id=d["lead_id"],
                priority_score=d.get("priority_score", 0),
                priority_band=d.get("priority_band", "C"),
                status=d["status"],
                validation_status=d.get("validation_status", "passed"),
                validation_issues=issues_list,
                assigned_to=d.get("assigned_to"),
                decision_by=d.get("decision_by"),
                decision_at=d.get("decision_at"),
                decision_reason=d.get("decision_reason"),
                created_at=d.get("created_at"),
                updated_at=d.get("updated_at"),
            )
        )
    return ReviewQueueListResponse(items=items, count=len(items))


@router.get("/outreach/review-queue/{item_id}", response_model=ReviewQueueItemResponse)
def get_review_queue_item(
    item_id: str,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> ReviewQueueItemResponse:
    try:
        row = _api.repo.get_review_queue_item(item_id)
        d = dict(row)
        v_issues = d.get("validation_issues", "[]")
        issues_list = json.loads(v_issues) if isinstance(v_issues, str) else (v_issues or [])
        return ReviewQueueItemResponse(
            id=d["id"],
            draft_id=d["draft_id"],
            campaign_id=d["campaign_id"],
            recipient_id=d["recipient_id"],
            lead_id=d["lead_id"],
            priority_score=d.get("priority_score", 0),
            priority_band=d.get("priority_band", "C"),
            status=d["status"],
            validation_status=d.get("validation_status", "passed"),
            validation_issues=issues_list,
            assigned_to=d.get("assigned_to"),
            decision_by=d.get("decision_by"),
            decision_at=d.get("decision_at"),
            decision_reason=d.get("decision_reason"),
            created_at=d.get("created_at"),
            updated_at=d.get("updated_at"),
        )
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="REVIEW_QUEUE_ITEM_NOT_FOUND")


@router.post("/outreach/review-queue/{item_id}/approve", response_model=ReviewQueueItemResponse)
def approve_review_queue_item(
    item_id: str,
    payload: ReviewQueueDecisionRequest,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.DRAFT_APPROVE)),
) -> ReviewQueueItemResponse:
    actor = actor_info.get("actor", "reviewer")
    try:
        row = _api.repo.get_review_queue_item(item_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="REVIEW_QUEUE_ITEM_NOT_FOUND")

    d = dict(row)
    draft_id = d["draft_id"]
    try:
        draft_row = _api.repo.get_email_draft(draft_id)
        draft = dict(draft_row) if draft_row else {}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    # Safety checks:
    # 1. Hallucination validation PASS required
    if draft.get("validation_status") != "passed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="CANNOT_APPROVE_UNVALIDATED_DRAFT: Draft failed hallucination guard.",
        )

    # 2. Suppression check at approval boundary
    recipient_row = _api.repo.get_campaign_recipient(draft["recipient_id"])
    if recipient_row:
        rec_email = recipient_row["email"]
        if _api.repo.is_suppressed(rec_email):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RECIPIENT_SUPPRESSED: Cannot approve draft for suppressed recipient.",
            )

    # Approve draft (sets draft status to 'approved', does NOT send)
    _api.repo.approve_email_draft(draft_id, actor)

    # Update review queue status
    _api.repo.update_review_queue_item_status(item_id, "approved", actor, payload.reason)

    # Record audit
    _api.repo.add_audit_event(
        action="draft_review_approved",
        entity_type="review_queue_item",
        entity_id=item_id,
        actor=actor,
        details=json.dumps({
            "draft_id": draft_id,
            "campaign_id": d["campaign_id"],
            "recipient_id": d["recipient_id"],
            "reason": payload.reason,
        }),
    )

    updated_row = _api.repo.get_review_queue_item(item_id)
    ud = dict(updated_row)
    v_issues = ud.get("validation_issues", "[]")
    issues_list = json.loads(v_issues) if isinstance(v_issues, str) else (v_issues or [])
    return ReviewQueueItemResponse(
        id=ud["id"],
        draft_id=ud["draft_id"],
        campaign_id=ud["campaign_id"],
        recipient_id=ud["recipient_id"],
        lead_id=ud["lead_id"],
        priority_score=ud.get("priority_score", 0),
        priority_band=ud.get("priority_band", "C"),
        status=ud["status"],
        validation_status=ud.get("validation_status", "passed"),
        validation_issues=issues_list,
        assigned_to=ud.get("assigned_to"),
        decision_by=ud.get("decision_by"),
        decision_at=ud.get("decision_at"),
        decision_reason=ud.get("decision_reason"),
        created_at=ud.get("created_at"),
        updated_at=ud.get("updated_at"),
    )


@router.post("/outreach/review-queue/{item_id}/reject", response_model=ReviewQueueItemResponse)
def reject_review_queue_item(
    item_id: str,
    payload: ReviewQueueDecisionRequest,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> ReviewQueueItemResponse:
    actor = actor_info.get("actor", "reviewer")
    try:
        row = _api.repo.get_review_queue_item(item_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="REVIEW_QUEUE_ITEM_NOT_FOUND")

    d = dict(row)
    draft_id = d["draft_id"]

    _api.repo.reject_email_draft(draft_id, actor, payload.reason)
    _api.repo.update_review_queue_item_status(item_id, "rejected", actor, payload.reason)

    _api.repo.add_audit_event(
        action="draft_review_rejected",
        entity_type="review_queue_item",
        entity_id=item_id,
        actor=actor,
        details=json.dumps({
            "draft_id": draft_id,
            "campaign_id": d["campaign_id"],
            "recipient_id": d["recipient_id"],
            "reason": payload.reason,
        }),
    )

    updated_row = _api.repo.get_review_queue_item(item_id)
    ud = dict(updated_row)
    v_issues = ud.get("validation_issues", "[]")
    issues_list = json.loads(v_issues) if isinstance(v_issues, str) else (v_issues or [])
    return ReviewQueueItemResponse(
        id=ud["id"],
        draft_id=ud["draft_id"],
        campaign_id=ud["campaign_id"],
        recipient_id=ud["recipient_id"],
        lead_id=ud["lead_id"],
        priority_score=ud.get("priority_score", 0),
        priority_band=ud.get("priority_band", "C"),
        status=ud["status"],
        validation_status=ud.get("validation_status", "passed"),
        validation_issues=issues_list,
        assigned_to=ud.get("assigned_to"),
        decision_by=ud.get("decision_by"),
        decision_at=ud.get("decision_at"),
        decision_reason=ud.get("decision_reason"),
        created_at=ud.get("created_at"),
        updated_at=ud.get("updated_at"),
    )
