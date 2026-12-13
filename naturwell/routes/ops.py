"""Operator endpoints: database, backups, provider circuits and probes, bounces."""
from __future__ import annotations

import json
import time
from typing import Any
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from ..bounces import process_bounce_mailbox
from ..auth import Permission, require_permission
from ..logging import (
    get_request_id,
    logger,
)
from ..rate_limiter import enforce_rate_limit
from ..repository import now
from ..schemas import (
    BackupResponse,
    DbCheckResponse,
    DiscoveryJobRecoverResponse,
    ProviderCircuitResetResponse,
    ProviderEventItem,
    ProviderHealthItem,
    ProviderOpsResponse,
    ProviderPilotRunsResponse,
    ProviderProbeRequest,
    ProviderProbeResponse,
)
from ..provider_gateway import ProviderException, registry

from .. import api as _api

router = APIRouter()


@router.get("/ops/db-check", response_model=DbCheckResponse)
def db_check(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> DbCheckResponse:
    data = _api.repo.check_integrity()
    return DbCheckResponse(**data)


@router.post("/ops/backup", response_model=BackupResponse)
def create_backup_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> BackupResponse:
    backup_path = _api.repo.create_backup()
    return BackupResponse(
        status="success",
        backup_path=backup_path,
        timestamp=now(),
    )


@router.post("/ops/recover-jobs", response_model=DiscoveryJobRecoverResponse)
def recover_jobs_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> DiscoveryJobRecoverResponse:
    data = _api.repo.recover_expired_job_leases()
    return DiscoveryJobRecoverResponse(**data)


@router.get("/ops/providers", response_model=ProviderOpsResponse)
def ops_providers(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> ProviderOpsResponse:
    health_items = registry.get_health_summary(_api.settings)
    providers_list = registry.list_providers(_api.settings)
    events = _api.repo.list_provider_events(limit=50) if hasattr(_api.repo, "list_provider_events") else []
    return ProviderOpsResponse(
        providers=providers_list,
        health=[
            ProviderHealthItem(
                provider=h.provider,
                category=h.category,
                enabled=h.enabled,
                configured=h.configured,
                available=h.available,
                state=h.state,
                circuit_state=h.circuit_state,
                last_error_code=h.last_error_code,
                last_success_at=h.last_success_at,
                failure_count=h.failure_count,
                updated_at=h.updated_at,
            )
            for h in health_items
        ],
        recent_events=[ProviderEventItem(**e) for e in events],
        timestamp=now(),
    )


@router.post("/ops/providers/{provider}/reset-circuit", response_model=ProviderCircuitResetResponse)
def ops_reset_circuit(
    provider: str,
    category: str = Query("ai", pattern="^(ai|search)$"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> ProviderCircuitResetResponse:
    reset_ok = registry.reset_circuit(category, provider)
    if not reset_ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"PROVIDER_NOT_FOUND: {provider}")
    # Also reset in DB if circuit state persisted
    if hasattr(_api.repo, "save_circuit_state"):
        _api.repo.save_circuit_state(provider, category, "CLOSED", 0, None, None)
    return ProviderCircuitResetResponse(
        provider=provider,
        status="success",
        reset=True,
        timestamp=now(),
    )


@router.post("/ops/providers/{provider}/probe", response_model=ProviderProbeResponse)
def ops_provider_probe(
    provider: str,
    payload: ProviderProbeRequest,
    request: Request,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> ProviderProbeResponse:
    # Dedicated single probe with explicit operator action
    actor_key = actor_info.get("actor") or (request.client.host if request.client else "system_admin")
    enforce_rate_limit(bucket=f"provider_probe:{provider}", limit=5, window_seconds=60, actor=actor_key)
    category = payload.category.lower()
    started_at_ts = time.time()
    req_id = get_request_id()

    cb = registry.get_circuit_breaker(category, provider)
    can_exec, cb_reason = cb.can_execute()
    if not can_exec:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"PROVIDER_CIRCUIT_OPEN: {cb_reason}",
        )

    if category == "ai":
        inst = registry.get_ai_provider(provider)
    else:
        inst = registry.get_search_provider(provider)

    if not inst:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"PROVIDER_NOT_FOUND: Provider '{provider}' in category '{category}' is not registered.",
        )

    probe_status = "ok"
    error_code = None
    probe_result: Any = None
    try:
        if callable(getattr(inst, "probe", None)):
            probe_result = inst.probe()
        elif callable(getattr(inst, "health", None)):
            probe_result = inst.health()
        else:
            probe_status = "error"
            error_code = "PROBE_NOT_SUPPORTED"

        if probe_status == "ok" and probe_result is not None:
            if hasattr(probe_result, "state") or hasattr(probe_result, "available"):
                state_val = str(getattr(probe_result, "state", "")).strip().lower()
                is_healthy = (
                    state_val in {"healthy", "ok"}
                    and bool(getattr(probe_result, "available", True))
                    and bool(getattr(probe_result, "configured", True))
                    and bool(getattr(probe_result, "enabled", True))
                )
                if not is_healthy:
                    probe_status = "unhealthy"
                    error_code = getattr(probe_result, "last_error_code", None) or f"PROVIDER_{(state_val or 'unhealthy').upper()}"
            elif isinstance(probe_result, dict):
                state_val = str(probe_result.get("state") or probe_result.get("status") or "").strip().lower()
                is_healthy = state_val in {"healthy", "ok"} and bool(probe_result.get("available", True))
                if not is_healthy:
                    probe_status = "unhealthy"
                    error_code = probe_result.get("last_error_code") or "PROVIDER_UNHEALTHY"
            elif isinstance(probe_result, bool) and not probe_result:
                probe_status = "unhealthy"
                error_code = "PROVIDER_UNHEALTHY"
    except ProviderException as pe:
        probe_status = "error"
        error_code = pe.code
    except (RuntimeError, ValueError, OSError, TimeoutError, LookupError) as exc:
        probe_status = "error"
        error_code = "PROBE_FAILED"
        logger.warning(
            event="provider_probe_failed",
            component="api",
            action="ops_provider_probe",
            entity_type="provider",
            entity_id=f"{category}:{provider}",
            request_id=req_id,
            details={"error_type": type(exc).__name__},
        )

    duration_ms = int((time.time() - started_at_ts) * 1000)

    _api.repo.add_audit_event(
        action="provider_probed",
        entity_type="provider",
        entity_id=f"{category}:{provider}",
        actor=actor_info.get("actor", "system_admin"),
        details=json.dumps({
            "provider": provider,
            "category": category,
            "status": probe_status,
            "error_code": error_code,
            "duration_ms": duration_ms,
            "request_id": req_id,
        }),
        request_id=req_id,
    )

    return ProviderProbeResponse(
        provider=provider,
        category=category,
        status=probe_status,
        latency_ms=duration_ms,
        error_code=error_code,
        timestamp=now(),
    )


@router.get("/ops/pilot/runs", response_model=ProviderPilotRunsResponse)
def ops_list_pilot_runs(
    limit: int = Query(50, ge=1, le=200),
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> ProviderPilotRunsResponse:
    runs = _api.repo.list_provider_pilot_runs(limit=limit)
    return ProviderPilotRunsResponse(
        runs=runs,
        count=len(runs),
    )


@router.post("/ops/bounces/process")
def process_bounces_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    """Read the dedicated bounce mailbox once and suppress hard-bounced recipients."""
    return process_bounce_mailbox(_api.settings, _api.repo)
