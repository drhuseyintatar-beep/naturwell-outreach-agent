"""Send execution: simulate, execute and execution intents."""
from __future__ import annotations

import json
from typing import Any
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Query, status
from ..auth import Permission, require_permission
from ..models import (
    ExecutionIntent,
)
from ..execution_governance import (
    ExecutionEligibilityEngine,
    calculate_execution_cost,
)
from ..repository import now
from ..schemas import (
    SimulationRequest,
    SimulationResponse,
    ExecutionRequest,
    ExecutionResponse,
    ExecutionIntentsResponse,
    ExecutionIntentItemResponse,
)
from ..services import (
    OutboundMailer,
)

from .. import api as _api

router = APIRouter()


@router.post("/outreach/execution/simulate", response_model=SimulationResponse)
def simulate_execution(
    payload: SimulationRequest,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> SimulationResponse:
    actor = actor_info.get("actor", "operator")
    draft_id = payload.draft_id
    
    # Initialize eligibility engine
    engine = ExecutionEligibilityEngine(_api.repo, _api.settings)
    result = engine.check_eligibility(draft_id, simulation_only=True)
    
    # Load details for intent creation
    try:
        draft_row = _api.repo.get_email_draft(draft_id)
        draft = dict(draft_row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    # Final suppression check immediately before intent creation
    recipient_row = _api.repo.get_campaign_recipient(draft["recipient_id"])
    rec_email = recipient_row["email"] if recipient_row else ""
    is_suppressed = _api.repo.is_suppressed(rec_email)
    
    intent_status = "simulated" if (result.eligible and not is_suppressed) else "blocked"
    blocking_reasons = list(result.blocking_reasons)
    if is_suppressed and "SUPPRESSION_ACTIVE" not in blocking_reasons:
        blocking_reasons.append("SUPPRESSION_ACTIVE")
        
    est_cost = calculate_execution_cost(draft.get("body_text", ""))
    
    # Try to find or create the execution intent idempotently
    intent_id = str(uuid4())
    intent = ExecutionIntent(
        id=intent_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        draft_id=draft_id,
        approval_id=draft.get("approved_version_id"),
        created_at=now(),
        status=intent_status,
        policy_version="v1",
        eligibility_snapshot={
            "eligible": len(blocking_reasons) == 0,
            "blocking_reasons": blocking_reasons,
            "reasons": list(result.reasons),
            "warnings": list(result.warnings),
        },
        simulation_only=True,
        provider="mock",
        idempotency_key=payload.idempotency_key,
        executed_at=now() if intent_status == "simulated" else None,
    )
    
    intent_row, created = _api.repo.get_or_create_execution_intent(intent)
    db_intent = dict(intent_row)
    
    # If newly created, record audit events
    if created:
        if db_intent["status"] == "simulated":
            _api.repo.add_audit_event(
                action="execution_simulated",
                entity_type="execution_intent",
                entity_id=db_intent["id"],
                actor=actor,
                details={"draft_id": draft_id, "estimated_cost": est_cost},
            )
        else:
            _api.repo.add_audit_event(
                action="execution_blocked",
                entity_type="execution_intent",
                entity_id=db_intent["id"],
                actor=actor,
                details={"draft_id": draft_id, "blocking_reasons": blocking_reasons},
            )
            if "SUPPRESSION_ACTIVE" in blocking_reasons:
                _api.repo.add_audit_event(
                    action="suppression_blocked",
                    entity_type="execution_intent",
                    entity_id=db_intent["id"],
                    actor=actor,
                    details={"draft_id": draft_id, "email": rec_email},
                )
                
    snap = json.loads(db_intent["eligibility_snapshot"]) if isinstance(db_intent["eligibility_snapshot"], str) else db_intent["eligibility_snapshot"]
    return SimulationResponse(
        intent_id=db_intent["id"],
        status=db_intent["status"],
        eligibility=snap.get("eligible", False),
        blocking_reasons=snap.get("blocking_reasons", []),
        estimated_cost=est_cost,
        simulation_only=bool(db_intent["simulation_only"]),
        policy_version=db_intent["policy_version"],
    )


@router.post("/outreach/execution/execute", response_model=ExecutionResponse)
def execute_outreach(
    payload: ExecutionRequest,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.DRAFT_APPROVE)),
) -> ExecutionResponse:
    actor = actor_info.get("actor", "operator")
    draft_id = payload.draft_id
    
    # Initialize eligibility engine
    engine = ExecutionEligibilityEngine(_api.repo, _api.settings)
    result = engine.check_eligibility(draft_id, simulation_only=False)
    
    try:
        draft_row = _api.repo.get_email_draft(draft_id)
        draft = dict(draft_row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    recipient_row = _api.repo.get_campaign_recipient(draft["recipient_id"])
    rec_email = recipient_row["email"] if recipient_row else ""
    is_suppressed = _api.repo.is_suppressed(rec_email)
    
    blocking_reasons = list(result.blocking_reasons)
    if is_suppressed and "SUPPRESSION_ACTIVE" not in blocking_reasons:
        blocking_reasons.append("SUPPRESSION_ACTIVE")
        
    est_cost = calculate_execution_cost(draft.get("body_text", ""))
    
    is_eligible = len(blocking_reasons) == 0
    intent_status = "eligible" if is_eligible else "blocked"
    error_code = None
    
    if "EXECUTION_DISABLED" in blocking_reasons:
        error_code = "EXECUTION_DISABLED"
    elif "SEND_KILL_SWITCH_ACTIVE" in blocking_reasons:
        error_code = "SEND_KILL_SWITCH_ACTIVE"
    elif "SUPPRESSION_ACTIVE" in blocking_reasons:
        error_code = "SUPPRESSION_ACTIVE"
        
    intent_id = str(uuid4())
    intent = ExecutionIntent(
        id=intent_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        draft_id=draft_id,
        approval_id=draft.get("approved_version_id"),
        created_at=now(),
        status=intent_status,
        policy_version="v1",
        eligibility_snapshot={
            "eligible": is_eligible,
            "blocking_reasons": blocking_reasons,
            "reasons": list(result.reasons),
            "warnings": list(result.warnings),
        },
        simulation_only=False,
        provider="mock",
        idempotency_key=payload.idempotency_key,
        error_code=error_code,
    )
    
    intent_row, created = _api.repo.get_or_create_execution_intent(intent)
    db_intent = dict(intent_row)
    
    if created:
        if db_intent["status"] == "blocked":
            action = "execution_disabled" if error_code in ("EXECUTION_DISABLED", "SEND_KILL_SWITCH_ACTIVE") else "execution_blocked"
            _api.repo.add_audit_event(
                action=action,
                entity_type="execution_intent",
                entity_id=db_intent["id"],
                actor=actor,
                details={"draft_id": draft_id, "error_code": error_code, "blocking_reasons": blocking_reasons},
            )
            if error_code == "SUPPRESSION_ACTIVE":
                _api.repo.add_audit_event(
                    action="suppression_blocked",
                    entity_type="execution_intent",
                    entity_id=db_intent["id"],
                    actor=actor,
                    details={"draft_id": draft_id, "email": rec_email},
                )
        else:
            _api.repo.add_audit_event(
                action="execution_eligible",
                entity_type="execution_intent",
                entity_id=db_intent["id"],
                actor=actor,
                details={"draft_id": draft_id},
            )
            
    if db_intent["status"] in ("eligible", "created"):
        mailer = OutboundMailer(_api.repo, _api.settings)
        try:
            _api.repo.update_execution_intent_status(db_intent["id"], "eligible")
            result_dict = mailer.execute_intent(db_intent["id"])
            
            return ExecutionResponse(
                intent_id=db_intent["id"],
                status=result_dict.get("status", "executed"),
                estimated_cost=est_cost,
                provider="hostinger",
                error_code=result_dict.get("error_code")
            )
        except ValueError as val_err:
            _api.repo.update_execution_intent_status(
                db_intent["id"],
                status="failed",
                error_code=str(val_err)
            )
            _api.repo.add_audit_event(
                action="execution_failed",
                entity_type="execution_intent",
                entity_id=db_intent["id"],
                actor=actor,
                details={"draft_id": draft_id, "error_code": str(val_err)},
            )
            error_code = str(val_err)
            
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=error_code or "EXECUTION_DISABLED"
    )


@router.get("/outreach/execution/intents", response_model=ExecutionIntentsResponse)
def list_execution_intents(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> ExecutionIntentsResponse:
    rows = _api.repo.list_execution_intents(limit=limit, offset=offset)
    intents: list[ExecutionIntentItemResponse] = []
    for r in rows:
        d = dict(r)
        snap_raw = d["eligibility_snapshot"]
        snap = json.loads(snap_raw) if isinstance(snap_raw, str) else (snap_raw or {})
        intents.append(
            ExecutionIntentItemResponse(
                id=d["id"],
                campaign_id=d["campaign_id"],
                recipient_id=d["recipient_id"],
                draft_id=d["draft_id"],
                approval_id=d.get("approval_id"),
                created_at=d["created_at"],
                status=d["status"],
                policy_version=d["policy_version"],
                eligibility_snapshot=snap,
                simulation_only=bool(d["simulation_only"]),
                provider=d["provider"],
                idempotency_key=d.get("idempotency_key"),
                executed_at=d.get("executed_at"),
                error_code=d.get("error_code"),
            )
        )
    return ExecutionIntentsResponse(intents=intents, count=len(intents))
