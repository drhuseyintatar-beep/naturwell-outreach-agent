"""Health checks, metrics and the Control Center page."""
from __future__ import annotations

import time
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from ..auth import Permission, require_permission
from ..repository import now
from ..schemas import (
    ConfigResponse,
    HealthResponse,
    LivenessResponse,
    MetricsSummaryResponse,
    ProviderHealthItem,
    ProviderHealthResponse,
    ReadinessResponse,
)
from ..provider_gateway import registry

from .. import api as _api

router = APIRouter()


@router.get("/", include_in_schema=False)
@router.get("/control-center", include_in_schema=False)
def serve_control_center() -> FileResponse:
    index_path = _api.STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CONTROL_CENTER_NOT_FOUND")
    return FileResponse(str(index_path))


APP_START_TIME = time.time()


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(
        service="naturwell-outreach-agent",
        status="healthy",
        version="2.0.0",
        test_mode=_api.settings.test_mode,
        require_human_approval=_api.settings.require_human_approval,
        database="connected" if _api.repo.db is not None else "disconnected",
        timestamp=now(),
    )


@router.get("/health/liveness", response_model=LivenessResponse)
def liveness() -> LivenessResponse:
    return LivenessResponse(
        status="alive",
        service="naturwell-outreach-agent",
        timestamp=now(),
        uptime_seconds=int(time.time() - APP_START_TIME),
    )


@router.get("/health/readiness", response_model=ReadinessResponse)
def readiness() -> ReadinessResponse:
    ready, reason = _api.repo.is_ready()
    if not ready:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"SERVICE_NOT_READY: {reason}",
        )
    integrity = _api.repo.check_integrity()
    return ReadinessResponse(
        status="ready",
        database="connected",
        integrity="ok",
        reason="READY",
        timestamp=now(),
        table_count=integrity.get("table_count", 0),
    )


@router.get("/health/config", response_model=ConfigResponse)
def config_introspection(
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> ConfigResponse:
    return ConfigResponse(configuration=_api.settings.safe_dict())


@router.get("/health/providers", response_model=ProviderHealthResponse)
def health_providers() -> ProviderHealthResponse:
    health_items = registry.get_health_summary(_api.settings)
    return ProviderHealthResponse(
        providers=[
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
        timestamp=now(),
    )


@router.get("/metrics/summary", response_model=MetricsSummaryResponse)
def metrics_summary(
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> MetricsSummaryResponse:
    data = _api.repo.get_metrics_summary()
    return MetricsSummaryResponse(**data)
