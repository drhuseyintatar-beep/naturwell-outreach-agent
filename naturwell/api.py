from __future__ import annotations

import dataclasses
import html
import json
import re
import time
import urllib.parse
from typing import Any
from uuid import uuid4
from pathlib import Path
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .ai_providers import (
    AIGenerationRequest,
    MockAIOutreachProvider,
    OUTREACH_PROMPT_VERSION,
    get_ai_outreach_provider,
)
from .ai_validation import validate_generated_draft
from .auth import AuthorizationService, Permission, Role, get_actor_identity, require_permission
from .config import Settings
from .discovery import (
    DiscoveryMetrics,
    MockPublicDirectoryAdapter,
    QualificationEngine,
    get_discovery_adapter,
    get_search_provider,
)
from .discovery_jobs import execute_discovery_job, run_due_jobs
from .idempotency import IdempotencyEngine
from .logging import (
    generate_request_id,
    get_request_id,
    logger,
    redact_sensitive_data,
    set_request_id,
)
from .models import (
    AIGenerationRecord,
    CampaignRecipient,
    DiscoveryCandidate,
    DiscoveryJob,
    DiscoveryRun,
    Draft,
    EmailDraft,
    EmailDraftVersion,
    Evidence,
    LeadInput,
    OutreachCampaign,
    OutreachOrchestrationRun,
    OutreachReviewQueueItem,
    ProviderPilotRun,
    ValidationResult,
    ExecutionIntent,
)
from .execution_governance import (
    ExecutionEligibilityEngine,
    DisabledExecutionDispatcher,
    calculate_execution_cost,
)
from .rate_limiter import enforce_rate_limit, rate_limiter
from .repository import Repository, now
from .schemas import (
    AIGenerateRequest,
    AIGenerationRecordResponse,
    AIPilotTestRequest,
    AIPilotTestResponse,
    AuditLogResponse,
    BackupResponse,
    BatchPromoteResponse,
    BulkPromoteRequest,
    CampaignAIGenerateResponse,
    CampaignCreate,
    CampaignGenerateDraftsResponse,
    CampaignRecipientResponse,
    CampaignResponse,
    CampaignSimulateApprovedResponse,
    CampaignSummaryResponse,
    CandidateCreate,
    CandidatePromoteRequest,
    CandidatePromoteResponse,
    CandidateQualifyResponse,
    CandidateRejectRequest,
    CandidateReviewWorkspaceSummary,
    ConfigResponse,
    DbCheckResponse,
    DiscoveryCandidateResponse,
    DiscoveryJobActionRequest,
    DiscoveryJobClaimRequest,
    DiscoveryJobClaimResponse,
    DiscoveryJobCreate,
    DiscoveryJobExecutionResult,
    DiscoveryJobRecoverResponse,
    DiscoveryJobResponse,
    DiscoveryJobRunResponse,
    DiscoveryJobUpdate,
    DiscoveryRunExecutionResponse,
    DiscoveryRunRequest,
    DiscoveryRunResponse,
    DiscoveryRunSummaryResponse,
    DraftApproveRequest,
    DraftRejectRequest,
    DraftResponse,
    DraftUpdateRequest,
    AIPilotTestRequest,
    AIPilotTestResponse,
    DiscoveryPilotRequest,
    DiscoveryPilotResponse,
    EmailDraftApproveRequest,
    EmailDraftRejectRequest,
    EmailDraftResponse,
    EmailDraftSimulateResponse,
    EmailDraftUpdateRequest,
    EmailDraftVersionResponse,
    ErrorDetail,
    ErrorEnvelope,
    HealthResponse,
    LeadCreate,
    LeadResponse,
    LivenessResponse,
    MetricsSummaryResponse,
    OrchestrationDryRunRequest,
    OrchestrationDryRunResponse,
    OrchestrationRunResponse,
    OrchestrationRunsListResponse,
    OrchestrationTriggerRequest,
    OutreachCampaignCreate,
    OutreachCampaignResponse,
    OutreachCampaignStatusRequest,
    OutreachCampaignUpdate,
    PaginatedAuditLogResponse,
    ProviderCircuitResetResponse,
    ProviderEventItem,
    ProviderHealthItem,
    ProviderHealthResponse,
    ProviderOpsResponse,
    ProviderPilotRunsResponse,
    ProviderProbeRequest,
    ProviderProbeResponse,
    ReadinessResponse,
    RealAIPilotRequest,
    RealAIPilotResponse,
    RealSearchPilotRequest,
    RealSearchPilotResponse,
    ReviewQueueDecisionRequest,
    ReviewQueueItemResponse,
    ReviewQueueListResponse,
    SimulationRequest,
    SimulationResponse,
    ExecutionRequest,
    ExecutionResponse,
    ExecutionIntentsResponse,
    ExecutionIntentItemResponse,
    RunCandidatesResponse,
    SearchPilotRequest,
    SearchPilotResponse,
    SendLogResponse,
    SuppressionCreate,
    SuppressionResponse,
    ValidationResultResponse,
)
from .ai_providers import AIGenerationRequest
from .outreach_orchestrator import LeadPriorityEngine, OutreachEligibilityEngine, OutreachOrchestrator
from .provider_gateway import ProviderErrorCode, ProviderException, registry
from .unsubscribe import verify_token as verify_unsubscribe_token
from .services import (
    OutboundMailer,
    build_draft,
    generate_campaign_drafts,
    revalidate_email_draft,
    score_lead,
)

settings = Settings.from_environment()
repo = Repository(settings.database_path)
mailer = OutboundMailer(repo, settings)
qualification_engine = QualificationEngine(repo)
discovery_adapter = get_discovery_adapter(
    adapter_type=settings.discovery_adapter_default,
    settings=settings,
)
ai_provider = get_ai_outreach_provider(settings, repo)
idempotency_engine = IdempotencyEngine(repo)
outreach_orchestrator = OutreachOrchestrator(repo, ai_provider)


def set_repository(new_repo: Repository) -> None:
    global repo, mailer, qualification_engine, discovery_adapter, idempotency_engine, ai_provider, outreach_orchestrator
    repo = new_repo
    mailer = OutboundMailer(repo, settings)
    qualification_engine = QualificationEngine(repo)
    discovery_adapter = get_discovery_adapter(
        adapter_type=settings.discovery_adapter_default,
        settings=settings,
    )
    idempotency_engine = IdempotencyEngine(repo)
    ai_provider = get_ai_outreach_provider(settings, repo)
    outreach_orchestrator = OutreachOrchestrator(repo, ai_provider)


def get_repository() -> Repository:
    return repo


# The interactive API docs map every endpoint; serve them only in TEST_MODE.
_DOCS_ENABLED = settings.test_mode

app = FastAPI(
    title="Naturwell Outreach Agent API",
    description="Human-approved outbound B2B outreach backend for Naturwell Healthcare.",
    version="2.0.0",
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)

def _authenticated_actor(actor_info: dict[str, Any]) -> str:
    """Return the verified caller identity for audit fields.

    Approval, rejection and edit records must name the authenticated caller.
    An ``actor`` value in a request body is never trusted for this.
    """
    return str(actor_info.get("actor") or actor_info.get("role") or "unknown")


STATIC_DIR = Path(__file__).parent / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.middleware("http")
async def correlation_and_logging_middleware(request: Request, call_next: Any) -> Response:
    """
    Middleware attaching X-Request-ID header and correlating structured logs.
    Guarantees X-Request-ID is present on every request and response.
    """
    incoming_req_id = request.headers.get("X-Request-ID")
    req_id = incoming_req_id.strip() if incoming_req_id and incoming_req_id.strip() else generate_request_id()
    set_request_id(req_id)

    logger.debug(
        event="http_request_started",
        component="api",
        action="receive_request",
        entity_type="http_request",
        entity_id=request.url.path,
        request_id=req_id,
        details={
            "method": request.method,
            "path": request.url.path,
            "client": request.client.host if request.client else "unknown",
        },
    )

    try:
        response = await call_next(request)
        response.headers["X-Request-ID"] = req_id
        path = request.url.path
        if path in ("/", "/control-center") or path.startswith("/static/"):
            # Make browsers revalidate the control center on every load so an
            # update never runs new HTML against a stale cached app.js/styles.css.
            response.headers["Cache-Control"] = "no-cache"
        return response
    except Exception as exc:
        logger.error(
            event="unhandled_exception",
            component="api",
            action="request_failed",
            entity_type="http_request",
            entity_id=request.url.path,
            request_id=req_id,
            details={"error_type": type(exc).__name__, "path": request.url.path},
        )
        raise exc


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    req_id = get_request_id()
    detail_str = str(exc.detail) if exc.detail is not None else "HTTP_ERROR"
    headers = dict(exc.headers or {})
    headers["X-Request-ID"] = req_id

    error_payload = {
        "error": {
            "code": detail_str,
            "message": detail_str,
            "request_id": req_id,
        },
        "detail": detail_str,
    }
    return JSONResponse(status_code=exc.status_code, content=error_payload, headers=headers)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    req_id = get_request_id()
    errors = exc.errors()
    msg = "; ".join([f"{'.'.join(str(l) for l in e.get('loc', []))}: {e.get('msg')}" for e in errors])
    headers = {"X-Request-ID": req_id}

    error_payload = {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": msg,
            "request_id": req_id,
        },
        "detail": errors,
    }
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, content=error_payload, headers=headers)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    req_id = get_request_id()
    logger.error(
        event="unhandled_exception",
        component="api",
        action="internal_server_error",
        entity_type="http_request",
        entity_id=request.url.path,
        request_id=req_id,
        details={"error_type": type(exc).__name__, "path": request.url.path},
    )
    headers = {"X-Request-ID": req_id}
    error_payload = {
        "error": {
            "code": "INTERNAL_SERVER_ERROR",
            "message": "An unexpected internal server error occurred.",
            "request_id": req_id,
        },
        "detail": "INTERNAL_SERVER_ERROR",
    }
    return JSONResponse(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, content=error_payload, headers=headers)


@app.exception_handler(ProviderException)
async def provider_exception_handler(request: Request, exc: ProviderException) -> JSONResponse:
    req_id = get_request_id()
    safe_msg = exc.sanitized_message
    logger.warning(
        event="provider_error",
        component="api",
        action="provider_error_response",
        entity_type="provider_error",
        entity_id=exc.code,
        request_id=req_id,
        details={"status_code": exc.status_code, "retryable": exc.retryable, "message": safe_msg},
    )
    headers = {"X-Request-ID": req_id}
    error_payload = {
        "error": {
            "code": exc.code,
            "message": safe_msg,
            "request_id": req_id,
        },
        "detail": safe_msg,
    }
    return JSONResponse(status_code=exc.status_code, content=error_payload, headers=headers)


@app.get("/", include_in_schema=False)
@app.get("/control-center", include_in_schema=False)
def serve_control_center() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CONTROL_CENTER_NOT_FOUND")
    return FileResponse(str(index_path))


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
        lead_row = repo.get_lead(row["lead_id"])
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


def _candidate_row_to_dict(row: Any) -> dict[str, Any]:
    evidence = json.loads(row["evidence"]) if row["evidence"] else []
    website_langs = json.loads(row["website_languages"]) if row["website_languages"] else []
    rationale = json.loads(row["score_rationale"]) if row["score_rationale"] else []

    score_val = row["score"] or 0
    status_val = row["status"]
    qual_reason = row["qualification_reason"] or ""

    review_summary = {
        "score": score_val,
        "qualification_status": status_val,
        "evidence_count": len(evidence),
        "has_contact_email": bool(row["contact_email"]),
        "has_company_name": bool(row["company_name"]),
        "has_website": bool(row["website_url"]),
        "review_ready": status_val in ("pending", "qualified"),
    }

    checks = {
        "valid_website": bool(row["website_url"] and len(row["website_url"]) >= 3),
        "valid_email": bool(row["contact_email"] and "@" in row["contact_email"]),
        "not_duplicate": bool("DUPLICATE" not in qual_reason),
        "not_suppressed": bool("SUPPRESSED" not in qual_reason),
        "has_evidence": bool(len(evidence) >= 1),
    }

    qual_rationale = {
        "score": score_val,
        "threshold": 50,
        "reason": qual_reason,
        "score_rationale": rationale,
        "checks": checks,
    }

    return {
        "id": row["id"],
        "candidate_id": row["id"],
        "company_name": row["company_name"],
        "website_url": row["website_url"],
        "website": row["website_url"],
        "website_key": row["website_key"],
        "market": row["market"],
        "sector": row["sector"],
        "contact_email": row["contact_email"],
        "email": row["contact_email"],
        "contact_name": row["contact_name"],
        "website_languages": website_langs,
        "audience_language": row["audience_language"],
        "language": row["audience_language"],
        "evidence": evidence,
        "discovery_source": row["discovery_source"],
        "discovery_run_id": row["discovery_run_id"] if "discovery_run_id" in row.keys() else None,
        "score": row["score"],
        "score_rationale": rationale,
        "status": row["status"],
        "qualification_status": row["status"],
        "qualification_reason": row["qualification_reason"],
        "promoted_lead_id": row["promoted_lead_id"],
        "discovered_at": row["discovered_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] if "updated_at" in row.keys() else None,
        "review_summary": review_summary,
        "qualification_rationale": qual_rationale,
    }


def _discovery_run_row_to_dict(row: Any) -> dict[str, Any]:
    rej_summary = json.loads(row["rejection_summary"]) if row["rejection_summary"] else {}
    err_summary = json.loads(row["error_summary"]) if row["error_summary"] else {}
    return {
        "id": row["id"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "status": row["status"],
        "adapter_type": row["adapter_type"],
        "query": row["query"],
        "market": row["market"],
        "requested_limit": row["requested_limit"],
        "search_depth": row["search_depth"],
        "fetch_impressum": bool(row["fetch_impressum"]),
        "auto_qualify": bool(row["auto_qualify"]),
        "discovered_count": row["discovered_count"],
        "fetched_count": row["fetched_count"],
        "candidate_count": row["candidate_count"],
        "qualified_count": row["qualified_count"],
        "rejected_count": row["rejected_count"],
        "promoted_count": row["promoted_count"],
        "robots_blocked_count": row["robots_blocked_count"],
        "ssrf_blocked_count": row["ssrf_blocked_count"],
        "fetch_error_count": row["fetch_error_count"],
        "timeout_count": row["timeout_count"],
        "duplicate_count": row["duplicate_count"],
        "rejection_summary": rej_summary,
        "error_summary": err_summary,
        "duration_ms": row["duration_ms"],
        "created_at": row["created_at"],
    }


def _discovery_job_row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "job_id": row["id"],
        "name": row["name"],
        "query": row["query"],
        "market": row["market"],
        "adapter_type": row["adapter_type"],
        "requested_limit": row["requested_limit"],
        "search_depth": row["search_depth"],
        "fetch_impressum": bool(row["fetch_impressum"]),
        "auto_qualify": bool(row["auto_qualify"]),
        "state": row["state"],
        "schedule": row["schedule"],
        "max_runs": row["max_runs"],
        "run_count": row["run_count"],
        "last_run_id": row["last_run_id"],
        "last_run_at": row["last_run_at"],
        "next_run_at": row["next_run_at"],
        "locked_by": row["locked_by"] if "locked_by" in row.keys() else None,
        "lease_until": row["lease_until"] if "lease_until" in row.keys() else None,
        "consecutive_failures": row["consecutive_failures"] if "consecutive_failures" in row.keys() else 0,
        "max_retries": row["max_retries"] if "max_retries" in row.keys() else 3,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"] if "updated_at" in row.keys() else None,
    }



APP_START_TIME = time.time()


# --- Observability, Health & Operations ---
@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(
        service="naturwell-outreach-agent",
        status="healthy",
        version="2.0.0",
        test_mode=settings.test_mode,
        require_human_approval=settings.require_human_approval,
        database="connected" if repo.db is not None else "disconnected",
        timestamp=now(),
    )


@app.get("/health/liveness", response_model=LivenessResponse)
def liveness() -> LivenessResponse:
    return LivenessResponse(
        status="alive",
        service="naturwell-outreach-agent",
        timestamp=now(),
        uptime_seconds=int(time.time() - APP_START_TIME),
    )


@app.get("/health/readiness", response_model=ReadinessResponse)
def readiness() -> ReadinessResponse:
    ready, reason = repo.is_ready()
    if not ready:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"SERVICE_NOT_READY: {reason}",
        )
    integrity = repo.check_integrity()
    return ReadinessResponse(
        status="ready",
        database="connected",
        integrity="ok",
        reason="READY",
        timestamp=now(),
        table_count=integrity.get("table_count", 0),
    )


@app.get("/health/config", response_model=ConfigResponse)
def config_introspection(
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> ConfigResponse:
    return ConfigResponse(configuration=settings.safe_dict())


@app.get("/health/providers", response_model=ProviderHealthResponse)
def health_providers() -> ProviderHealthResponse:
    health_items = registry.get_health_summary(settings)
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


@app.get("/metrics/summary", response_model=MetricsSummaryResponse)
def metrics_summary(
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> MetricsSummaryResponse:
    data = repo.get_metrics_summary()
    return MetricsSummaryResponse(**data)


@app.get("/ops/db-check", response_model=DbCheckResponse)
def db_check(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> DbCheckResponse:
    data = repo.check_integrity()
    return DbCheckResponse(**data)


@app.post("/ops/backup", response_model=BackupResponse)
def create_backup_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> BackupResponse:
    backup_path = repo.create_backup()
    return BackupResponse(
        status="success",
        backup_path=backup_path,
        timestamp=now(),
    )


@app.post("/ops/recover-jobs", response_model=DiscoveryJobRecoverResponse)
def recover_jobs_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> DiscoveryJobRecoverResponse:
    data = repo.recover_expired_job_leases()
    return DiscoveryJobRecoverResponse(**data)


@app.get("/ops/providers", response_model=ProviderOpsResponse)
def ops_providers(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> ProviderOpsResponse:
    health_items = registry.get_health_summary(settings)
    providers_list = registry.list_providers(settings)
    events = repo.list_provider_events(limit=50) if hasattr(repo, "list_provider_events") else []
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


@app.post("/ops/providers/{provider}/reset-circuit", response_model=ProviderCircuitResetResponse)
def ops_reset_circuit(
    provider: str,
    category: str = Query("ai", pattern="^(ai|search)$"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> ProviderCircuitResetResponse:
    reset_ok = registry.reset_circuit(category, provider)
    if not reset_ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"PROVIDER_NOT_FOUND: {provider}")
    # Also reset in DB if circuit state persisted
    if hasattr(repo, "save_circuit_state"):
        repo.save_circuit_state(provider, category, "CLOSED", 0, None, None)
    return ProviderCircuitResetResponse(
        provider=provider,
        status="success",
        reset=True,
        timestamp=now(),
    )


# --- Phase 5.2 Live AI & Search Pilot Endpoints ---

@app.post("/ops/ai/pilot/test", response_model=AIPilotTestResponse)
def ops_ai_pilot_test(
    payload: AIPilotTestRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> AIPilotTestResponse:
    if not settings.external_provider_mode:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="EXTERNAL_PROVIDER_MODE_DISABLED")
    if not settings.ai_provider_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="AI_PROVIDER_DISABLED")
    if not settings.live_ai_pilot_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="LIVE_AI_PILOT_DISABLED")

    draft_id = payload.draft_id
    try:
        draft_row = repo.get_email_draft(draft_id)
        draft = dict(draft_row) if draft_row else {}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    lead = dict(repo.get_lead(draft["lead_id"]))
    campaign = dict(repo.get_outreach_campaign(draft["campaign_id"]))
    recipient = dict(repo.get_campaign_recipient(draft["recipient_id"]))

    evidence_list = _extract_lead_evidence_list(lead)
    raw_rationale = lead["score_rationale"]
    if isinstance(raw_rationale, str):
        try:
            score_rationale = json.loads(raw_rationale)
        except Exception:
            score_rationale = []
    else:
        score_rationale = raw_rationale or []

    gen_request = AIGenerationRequest(
        draft_id=draft_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        lead_id=draft["lead_id"],
        lead=lead,
        campaign=campaign,
        verified_evidence=evidence_list,
        search_context=f"Live AI Pilot test targeting {lead['market']} healthcare partner",
        qualification_rationale=score_rationale,
        preferred_language=payload.preferred_language or draft["language"],
    )

    started_at_ts = time.time()
    req_id = get_request_id()

    # Invoke real AI via gateway
    gen_result = ai_provider.generate_outreach(gen_request)
    duration_ms = int((time.time() - started_at_ts) * 1000)

    val_issues = gen_result.validation_result.issues
    val_status = "passed" if gen_result.validation_result.is_valid else "validation_failed"

    draft_version = int(draft.get("version", 1))
    if gen_result.validation_result.is_valid:
        selected_sub = gen_result.subject_variants[0] if gen_result.subject_variants else draft["subject"]
        updated_row = repo.update_email_draft(
            draft_id=draft_id,
            subject=selected_sub,
            selected_subject=selected_sub,
            body_text=gen_result.body_text,
            change_summary=f"Live AI Pilot ({gen_result.provider}/{gen_result.model})",
            actor=actor_info.get("actor", "system_admin"),
            force_new_version=True,
        )
        if isinstance(updated_row, (int, float)):
            draft_version = int(updated_row)
        elif updated_row is not None and hasattr(updated_row, "__getitem__"):
            draft_version = int(updated_row["version"])
        else:
            draft_version = draft_version + 1
    else:
        conn = repo._connection
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE email_drafts SET validation_status = 'validation_failed', validation_issues = ? WHERE id = ?",
                (json.dumps(val_issues), draft_id),
            )
            conn.commit()
        finally:
            cursor.close()

    # Persist AIGenerationRecord
    rec_id = str(uuid4())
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
        validation_status="passed" if gen_result.validation_result.is_valid else "failed",
        validation_issues=val_issues,
        status="success" if gen_result.validation_result.is_valid else "needs_review",
        error_message=gen_result.error_message,
        generation_attempt_id=str(uuid4()),
        request_id=req_id,
        retry_count=0,
        started_at=now(),
        finished_at=now(),
        failure_code=None if gen_result.validation_result.is_valid else "VALIDATION_FAILED",
        created_at=now(),
        created_by=actor_info.get("actor", "system_admin"),
    )
    repo.create_ai_generation_record(record)

    return AIPilotTestResponse(
        provider=gen_result.provider,
        model=gen_result.model,
        generation_id=rec_id,
        draft_version=draft_version,
        validation_status=val_status,
        validation_issues=val_issues,
        duration_ms=duration_ms,
        request_id=req_id,
        status="success" if gen_result.validation_result.is_valid else "validation_failed",
        timestamp=now(),
    )


@app.post("/ops/search/pilot", response_model=SearchPilotResponse)
def ops_search_pilot(
    payload: SearchPilotRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> SearchPilotResponse:
    if not settings.external_provider_mode:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="EXTERNAL_PROVIDER_MODE_DISABLED")
    if not settings.search_provider_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="SEARCH_PROVIDER_DISABLED")
    if not settings.live_search_pilot_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="LIVE_SEARCH_PILOT_DISABLED")

    req_id = get_request_id()
    started_at_ts = time.time()
    bounded_limit = min(max(1, payload.limit), 10)

    from .discovery import get_search_gateway
    search_gw = get_search_gateway(settings, repo)
    results = search_gw.search(query=payload.query, market=payload.market, limit=bounded_limit)
    duration_ms = int((time.time() - started_at_ts) * 1000)

    urls = [r.url if hasattr(r, "url") else str(r) for r in results]
    provider_name = settings.search_provider or "mock"

    return SearchPilotResponse(
        provider=provider_name,
        request_id=req_id,
        duration_ms=duration_ms,
        result_count=len(urls),
        candidate_urls=urls,
        timestamp=now(),
    )


@app.post("/ops/discovery/pilot", response_model=DiscoveryPilotResponse)
def ops_discovery_pilot(
    payload: DiscoveryPilotRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> DiscoveryPilotResponse:
    if not settings.external_provider_mode:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="EXTERNAL_PROVIDER_MODE_DISABLED")
    if not settings.search_provider_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="SEARCH_PROVIDER_DISABLED")
    if not settings.live_search_pilot_enabled:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="LIVE_SEARCH_PILOT_DISABLED")

    req_id = get_request_id()
    started_at_ts = time.time()
    bounded_limit = min(max(1, payload.limit), 10)

    if (settings.search_provider or "mock") == "mock":
        discovery_engine = MockPublicDirectoryAdapter()
    else:
        from .discovery import LiveWebDiscoveryAdapter, get_search_gateway
        search_gw = get_search_gateway(settings, repo)
        discovery_engine = LiveWebDiscoveryAdapter(
            search_provider=search_gw,
            max_pages_per_site=settings.discovery_max_pages_per_site,
            rate_limit_delay=settings.discovery_rate_limit_delay,
        )

    metrics = DiscoveryMetrics()
    candidates = discovery_engine.discover(
        query=payload.query,
        market=payload.market,
        limit=bounded_limit,
        metrics=metrics,
    )

    run_id = str(uuid4())
    run_rec = DiscoveryRun(
        id=run_id,
        started_at=now(),
        finished_at=now(),
        status="completed",
        adapter_type="live_pilot",
        query=payload.query,
        market=payload.market,
        requested_limit=bounded_limit,
        search_depth=1,
        fetch_impressum=True,
        auto_qualify=True,
        discovered_count=len(candidates),
        fetched_count=metrics.fetched_count,
        candidate_count=len(candidates),
        qualified_count=0,
        rejected_count=0,
        promoted_count=0,
        robots_blocked_count=metrics.robots_blocked_count,
        ssrf_blocked_count=metrics.ssrf_blocked_count,
        fetch_error_count=metrics.fetch_error_count,
        timeout_count=0,
        duplicate_count=metrics.duplicate_count,
        rejection_summary={},
        error_summary={},
        duration_ms=int((time.time() - started_at_ts) * 1000),
        created_at=now(),
    )
    repo.create_discovery_run(run_rec)

    qualified_count = 0
    rejected_count = 0
    candidate_dicts = []

    for cand in candidates:
        status, score, rationale, reason = qualification_engine.qualify_candidate(cand)
        updated_cand = dataclasses.replace(
            cand,
            status=status,
            score=score,
            score_rationale=rationale,
            qualification_reason=reason,
            discovery_run_id=run_id,
        )
        if status == "qualified":
            qualified_count += 1
        elif status == "rejected":
            rejected_count += 1
        try:
            repo.add_candidate(updated_cand)
        except Exception:
            pass
        candidate_dicts.append({
            "id": updated_cand.id,
            "company_name": updated_cand.company_name,
            "website_url": updated_cand.website_url,
            "market": updated_cand.market,
            "score": updated_cand.score,
            "status": updated_cand.status,
            "qualification_reason": updated_cand.qualification_reason,
        })

    duration_ms = int((time.time() - started_at_ts) * 1000)
    provider_name = settings.search_provider or "mock"

    return DiscoveryPilotResponse(
        run_id=run_id,
        provider=provider_name,
        request_id=req_id,
        duration_ms=duration_ms,
        discovered_count=len(candidates),
        qualified_count=qualified_count,
        rejected_count=rejected_count,
        candidates=candidate_dicts,
        timestamp=now(),
    )


# ============================================================================
# Phase 5.3: Controlled Real Provider Pilot Endpoints
# ============================================================================

@app.post("/ops/ai/pilot/real", response_model=RealAIPilotResponse)
def ops_ai_pilot_real(
    payload: RealAIPilotRequest,
    request: Request,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> RealAIPilotResponse:
    # 1. Gate Checks: ALL gates must be true
    if not settings.external_provider_mode or not settings.ai_provider_enabled or not settings.live_ai_pilot_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="PILOT_DISABLED: external_provider_mode, ai_provider_enabled, and live_ai_pilot_enabled must all be enabled.",
        )

    # 2. Hard Limits: bounded rate per actor
    actor_key = actor_info.get("actor") or (request.client.host if request.client else "system_admin")
    enforce_rate_limit(bucket="ai_pilot_real", limit=10, window_seconds=60, actor=actor_key)

    # 3. Provider selection and configuration check
    active_provider_name = settings.ai_provider or "openai"
    provider_inst = registry.get_ai_provider(active_provider_name)
    if not provider_inst:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"PROVIDER_NOT_FOUND: AI provider '{active_provider_name}' is not registered.",
        )

    # 4. Check Circuit Breaker
    cb = registry.get_circuit_breaker("ai", active_provider_name)
    can_exec, cb_reason = cb.can_execute()
    if not can_exec:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"PROVIDER_CIRCUIT_OPEN: {cb_reason}",
        )

    draft_id = payload.draft_id
    try:
        draft_row = repo.get_email_draft(draft_id)
        draft = dict(draft_row) if draft_row else {}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    lead = dict(repo.get_lead(draft["lead_id"]))
    campaign = dict(repo.get_outreach_campaign(draft["campaign_id"]))
    recipient = dict(repo.get_campaign_recipient(draft["recipient_id"]))

    evidence_list = _extract_lead_evidence_list(lead)
    raw_rationale = lead.get("score_rationale", [])
    if isinstance(raw_rationale, str):
        try:
            score_rationale = json.loads(raw_rationale)
        except Exception:
            score_rationale = []
    else:
        score_rationale = raw_rationale or []

    gen_request = AIGenerationRequest(
        draft_id=draft_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        lead_id=draft["lead_id"],
        lead=lead,
        campaign=campaign,
        verified_evidence=evidence_list,
        search_context=f"Controlled Real AI Pilot targeting {lead.get('market', 'DE')} healthcare partner",
        qualification_rationale=score_rationale,
        preferred_language=payload.preferred_language or draft.get("language", "de"),
    )

    started_at_ts = time.time()
    started_at_iso = now()
    req_id = get_request_id()

    # Record start audit
    start_audit_id = repo.add_audit_event(
        action="real_ai_pilot_started",
        entity_type="draft",
        entity_id=draft_id,
        actor=actor_info.get("actor", "system_admin"),
        details=json.dumps({
            "provider": active_provider_name,
            "draft_id": draft_id,
            "campaign_id": draft["campaign_id"],
            "request_id": req_id,
        }),
        request_id=req_id,
    )

    pilot_run_id = str(uuid4())
    generation_id = str(uuid4())

    try:
        gen_result = ai_provider.generate_outreach(gen_request)
    except ProviderException as pe:
        duration_ms = int((time.time() - started_at_ts) * 1000)
        repo.create_provider_pilot_run(
            ProviderPilotRun(
                id=pilot_run_id,
                provider_type="ai",
                provider_name=active_provider_name,
                operation="real_generation",
                status="failed",
                started_at=started_at_iso,
                finished_at=now(),
                latency_ms=duration_ms,
                request_count=1,
                result_count=0,
                token_usage={},
                estimated_cost=0.0,
                validation_status="error",
                error_code=pe.code,
                details={"error_message": pe.sanitized_message},
            )
        )
        repo.add_audit_event(
            action="real_ai_pilot_failed",
            entity_type="draft",
            entity_id=draft_id,
            actor=actor_info.get("actor", "system_admin"),
            details=json.dumps({
                "provider": active_provider_name,
                "error_code": pe.code,
                "error_message": pe.sanitized_message,
                "duration_ms": duration_ms,
                "request_id": req_id,
            }),
            request_id=req_id,
        )
        status_code = status.HTTP_504_GATEWAY_TIMEOUT if pe.code == "PROVIDER_TIMEOUT" else (
            status.HTTP_429_TOO_MANY_REQUESTS if pe.code == "PROVIDER_RATE_LIMITED" else (
                status.HTTP_503_SERVICE_UNAVAILABLE if pe.code in ["PROVIDER_CIRCUIT_OPEN", "PROVIDER_UNAVAILABLE"] else status.HTTP_502_BAD_GATEWAY
            )
        )
        raise HTTPException(status_code=status_code, detail=f"{pe.code}: {pe.sanitized_message}")
    except Exception as exc:
        duration_ms = int((time.time() - started_at_ts) * 1000)
        repo.create_provider_pilot_run(
            ProviderPilotRun(
                id=pilot_run_id,
                provider_type="ai",
                provider_name=active_provider_name,
                operation="real_generation",
                status="failed",
                started_at=started_at_iso,
                finished_at=now(),
                latency_ms=duration_ms,
                request_count=1,
                result_count=0,
                token_usage={},
                estimated_cost=0.0,
                validation_status="error",
                error_code="PROVIDER_ERROR",
                details={"error_message": str(exc)},
            )
        )
        repo.add_audit_event(
            action="real_ai_pilot_failed",
            entity_type="draft",
            entity_id=draft_id,
            actor=actor_info.get("actor", "system_admin"),
            details=json.dumps({
                "provider": active_provider_name,
                "error_code": "PROVIDER_ERROR",
                "duration_ms": duration_ms,
                "request_id": req_id,
            }),
            request_id=req_id,
        )
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"PROVIDER_ERROR: {str(exc)}")

    duration_ms = int((time.time() - started_at_ts) * 1000)
    val_issues = gen_result.validation_result.issues
    val_status = "passed" if gen_result.validation_result.is_valid else "validation_failed"

    # Deterministic token & cost accounting
    estimated_input_tokens = len(gen_request.search_context.split()) * 2 + 100
    estimated_output_tokens = len(gen_result.body_text.split()) * 2 + 20
    token_usage = {
        "input_tokens": estimated_input_tokens,
        "output_tokens": estimated_output_tokens,
        "total_tokens": estimated_input_tokens + estimated_output_tokens,
        "usage_status": "estimated",
    }
    estimated_cost = round((estimated_input_tokens * 0.0000015) + (estimated_output_tokens * 0.000002), 6)

    draft_version = int(draft.get("version", 1))
    if gen_result.validation_result.is_valid:
        selected_sub = gen_result.subject_variants[0] if gen_result.subject_variants else draft.get("subject", "")
        updated_row = repo.update_email_draft(
            draft_id=draft_id,
            subject=selected_sub,
            selected_subject=selected_sub,
            body_text=gen_result.body_text,
            change_summary=f"Real AI Pilot ({gen_result.provider}/{gen_result.model})",
            actor=actor_info.get("actor", "system_admin"),
            force_new_version=True,
        )
        if isinstance(updated_row, (int, float)):
            draft_version = int(updated_row)
        elif updated_row is not None and hasattr(updated_row, "__getitem__"):
            draft_version = int(updated_row["version"])
        else:
            draft_version = draft_version + 1
    else:
        conn = repo._connection
        cursor = conn.cursor()
        try:
            cursor.execute(
                "UPDATE email_drafts SET validation_status = 'validation_failed', validation_issues = ? WHERE id = ?",
                (json.dumps(val_issues), draft_id),
            )
            conn.commit()
        except Exception:
            pass

    # Save generation record
    rec = AIGenerationRecord(
        id=generation_id,
        draft_id=draft_id,
        campaign_id=draft["campaign_id"],
        recipient_id=draft["recipient_id"],
        lead_id=draft["lead_id"],
        provider=gen_result.provider,
        model=gen_result.model,
        prompt_version=OUTREACH_PROMPT_VERSION,
        subject_variants=gen_result.subject_variants,
        body_text=gen_result.body_text,
        personalization_context=gen_result.personalization_context,
        evidence_references=gen_result.evidence_references,
        confidence_score=gen_result.validation_result.confidence_score,
        validation_status="passed" if gen_result.validation_result.is_valid else "failed",
        validation_issues=val_issues,
        status="success" if gen_result.validation_result.is_valid else "needs_review",
        error_message=None if gen_result.validation_result.is_valid else "; ".join(val_issues),
        request_id=req_id,
        started_at=started_at_iso,
        finished_at=now(),
    )
    repo.create_ai_generation_record(rec)

    # Persist pilot run
    repo.create_provider_pilot_run(
        ProviderPilotRun(
            id=pilot_run_id,
            provider_type="ai",
            provider_name=gen_result.provider,
            operation="real_generation",
            status="success" if gen_result.validation_result.is_valid else "validation_failed",
            started_at=started_at_iso,
            finished_at=now(),
            latency_ms=duration_ms,
            request_count=1,
            result_count=1,
            token_usage=token_usage,
            estimated_cost=estimated_cost,
            validation_status=val_status,
            error_code=None if gen_result.validation_result.is_valid else "VALIDATION_FAILED",
            details={
                "model": gen_result.model,
                "draft_id": draft_id,
                "draft_version": draft_version,
                "validation_issues": val_issues,
            },
        )
    )

    audit_action = "real_ai_pilot_succeeded" if gen_result.validation_result.is_valid else "real_ai_pilot_validation_failed"
    audit_id = repo.add_audit_event(
        action=audit_action,
        entity_type="draft",
        entity_id=draft_id,
        actor=actor_info.get("actor", "system_admin"),
        details=json.dumps({
            "provider": gen_result.provider,
            "model": gen_result.model,
            "draft_id": draft_id,
            "draft_version": draft_version,
            "validation_status": val_status,
            "validation_issues": val_issues,
            "duration_ms": duration_ms,
            "token_usage": token_usage,
            "estimated_cost": estimated_cost,
            "request_id": req_id,
            "pilot_run_id": pilot_run_id,
        }),
        request_id=req_id,
    )

    return RealAIPilotResponse(
        status="success" if gen_result.validation_result.is_valid else "validation_failed",
        provider=gen_result.provider,
        model=gen_result.model,
        draft_id=draft_id,
        draft_version=draft_version,
        validation_status=val_status,
        validation_issues=val_issues,
        duration_ms=duration_ms,
        token_usage=token_usage,
        estimated_cost=estimated_cost,
        generation_id=generation_id,
        pilot_run_id=pilot_run_id,
        audit_id=audit_id,
        request_id=req_id,
        timestamp=now(),
    )


@app.post("/ops/search/pilot/real", response_model=RealSearchPilotResponse)
def ops_search_pilot_real(
    payload: RealSearchPilotRequest,
    request: Request,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> RealSearchPilotResponse:
    # 1. Gate Checks: ALL gates must be true
    if not settings.external_provider_mode or not settings.search_provider_enabled or not settings.live_search_pilot_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="PILOT_DISABLED: external_provider_mode, search_provider_enabled, and live_search_pilot_enabled must all be enabled.",
        )

    # 2. Hard Limits: exactly 1 search bounded to <= 10 results
    actor_key = actor_info.get("actor") or (request.client.host if request.client else "system_admin")
    enforce_rate_limit(bucket="search_pilot_real", limit=10, window_seconds=60, actor=actor_key)
    limit = min(payload.limit, 10)

    # 3. Provider check & explicit fail-closed validation when non-mock provider is selected
    active_search_provider_name = (settings.search_provider or "mock").strip().lower()
    if active_search_provider_name != "mock" and (not settings.search_api_key or not settings.search_api_key.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"PROVIDER_NOT_CONFIGURED: External search provider '{active_search_provider_name}' requires NATURWELL_SEARCH_API_KEY.",
        )

    adapter_type_used = "mock" if active_search_provider_name == "mock" else "live"

    # 4. Check Circuit Breaker
    cb = registry.get_circuit_breaker("search", active_search_provider_name)
    can_exec, cb_reason = cb.can_execute()
    if not can_exec:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"PROVIDER_CIRCUIT_OPEN: {cb_reason}",
        )

    started_at_ts = time.time()
    started_at_iso = now()
    req_id = get_request_id()
    pilot_run_id = str(uuid4())

    repo.add_audit_event(
        action="real_search_pilot_started",
        entity_type="search_query",
        entity_id=payload.query[:64],
        actor=actor_info.get("actor", "system_admin"),
        details=json.dumps({
            "provider": active_search_provider_name,
            "adapter_type": adapter_type_used,
            "query": payload.query,
            "market": payload.market,
            "limit": limit,
            "request_id": req_id,
        }),
        request_id=req_id,
    )

    try:
        # Search Provider -> SSRF -> RobotsGuard -> SafeHttpFetcher -> EvidenceScraper -> QualificationEngine -> DiscoveryCandidate
        if adapter_type_used == "live":
            from .discovery import get_search_gateway
            search_gw = get_search_gateway(settings, repo)
            pilot_adapter = get_discovery_adapter(
                adapter_type="live",
                settings=settings,
                search_provider=search_gw,
            )
        else:
            pilot_adapter = get_discovery_adapter(
                adapter_type="mock",
                settings=settings,
            )

        candidates = pilot_adapter.discover(
            query=payload.query,
            market=payload.market,
            limit=limit,
            search_depth=1,
            fetch_impressum=True,
        )
    except ProviderException as pe:
        duration_ms = int((time.time() - started_at_ts) * 1000)
        repo.create_provider_pilot_run(
            ProviderPilotRun(
                id=pilot_run_id,
                provider_type="search",
                provider_name=active_search_provider_name,
                operation="real_search",
                status="failed",
                started_at=started_at_iso,
                finished_at=now(),
                latency_ms=duration_ms,
                request_count=1,
                result_count=0,
                token_usage={},
                estimated_cost=0.0,
                error_code=pe.code,
                details={"error_message": pe.sanitized_message},
            )
        )
        repo.add_audit_event(
            action="real_search_pilot_failed",
            entity_type="search_query",
            entity_id=payload.query[:64],
            actor=actor_info.get("actor", "system_admin"),
            details=json.dumps({
                "provider": active_search_provider_name,
                "error_code": pe.code,
                "error_message": pe.sanitized_message,
                "duration_ms": duration_ms,
                "request_id": req_id,
            }),
            request_id=req_id,
        )
        status_code = status.HTTP_504_GATEWAY_TIMEOUT if pe.code == "PROVIDER_TIMEOUT" else (
            status.HTTP_429_TOO_MANY_REQUESTS if pe.code == "PROVIDER_RATE_LIMITED" else (
                status.HTTP_503_SERVICE_UNAVAILABLE if pe.code in ["PROVIDER_CIRCUIT_OPEN", "PROVIDER_UNAVAILABLE"] else status.HTTP_502_BAD_GATEWAY
            )
        )
        raise HTTPException(status_code=status_code, detail=f"{pe.code}: {pe.sanitized_message}")
    except Exception as exc:
        duration_ms = int((time.time() - started_at_ts) * 1000)
        repo.create_provider_pilot_run(
            ProviderPilotRun(
                id=pilot_run_id,
                provider_type="search",
                provider_name=active_search_provider_name,
                operation="real_search",
                status="failed",
                started_at=started_at_iso,
                finished_at=now(),
                latency_ms=duration_ms,
                request_count=1,
                result_count=0,
                token_usage={},
                estimated_cost=0.0,
                error_code="PROVIDER_ERROR",
                details={"error_message": str(exc)},
            )
        )
        repo.add_audit_event(
            action="real_search_pilot_failed",
            entity_type="search_query",
            entity_id=payload.query[:64],
            actor=actor_info.get("actor", "system_admin"),
            details=json.dumps({
                "provider": active_search_provider_name,
                "error_code": "PROVIDER_ERROR",
                "duration_ms": duration_ms,
                "request_id": req_id,
            }),
            request_id=req_id,
        )
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=f"PROVIDER_ERROR: {str(exc)}")

    accepted_count = 0
    rejected_count = 0
    rejection_reasons = []
    candidate_ids = []
    evidence_count = 0

    run_id = str(uuid4())
    run_rec = DiscoveryRun(
        id=run_id,
        started_at=started_at_iso,
        finished_at=now(),
        status="completed",
        adapter_type="real_search_pilot",
        query=payload.query,
        market=payload.market,
        requested_limit=limit,
        search_depth=1,
        fetch_impressum=True,
        auto_qualify=False,
    )
    repo.create_discovery_run(run_rec)

    for cand in candidates:
        st, sc, rat, reason = qualification_engine.qualify_candidate(cand)
        updated_cand = dataclasses.replace(
            cand,
            status=st,
            score=sc,
            score_rationale=rat,
            qualification_reason=reason,
            discovery_run_id=run_id,
        )
        if st == "qualified":
            accepted_count += 1
        elif st == "rejected":
            rejected_count += 1
            if reason and reason not in rejection_reasons:
                rejection_reasons.append(reason)
        evidence_count += len(updated_cand.evidence or [])
        try:
            repo.add_candidate(updated_cand)
            candidate_ids.append(updated_cand.id)
        except Exception:
            pass

    duration_ms = int((time.time() - started_at_ts) * 1000)

    repo.create_provider_pilot_run(
        ProviderPilotRun(
            id=pilot_run_id,
            provider_type="search",
            provider_name=active_search_provider_name,
            operation="real_search",
            status="success",
            started_at=started_at_iso,
            finished_at=now(),
            latency_ms=duration_ms,
            request_count=1,
            result_count=len(candidates),
            token_usage={},
            estimated_cost=0.01,
            validation_status="qualified" if accepted_count > 0 else "none_qualified",
            error_code=None,
            details={
                "adapter_type": adapter_type_used,
                "query": payload.query,
                "market": payload.market,
                "accepted_count": accepted_count,
                "rejected_count": rejected_count,
                "rejection_reasons": rejection_reasons,
            },
        )
    )

    audit_id = repo.add_audit_event(
        action="real_search_pilot_succeeded",
        entity_type="search_query",
        entity_id=payload.query[:64],
        actor=actor_info.get("actor", "system_admin"),
        details=json.dumps({
            "provider": active_search_provider_name,
            "adapter_type": adapter_type_used,
            "query": payload.query,
            "market": payload.market,
            "result_count": len(candidates),
            "accepted_count": accepted_count,
            "rejected_count": rejected_count,
            "duration_ms": duration_ms,
            "pilot_run_id": pilot_run_id,
            "request_id": req_id,
        }),
        request_id=req_id,
    )

    return RealSearchPilotResponse(
        status="success",
        provider=active_search_provider_name,
        adapter_type=adapter_type_used,
        query=payload.query,
        market=payload.market,
        result_count=len(candidates),
        accepted_candidates=accepted_count,
        rejected_candidates=rejected_count,
        rejection_reasons=rejection_reasons,
        evidence_count=evidence_count,
        candidate_ids=candidate_ids,
        duration_ms=duration_ms,
        pilot_run_id=pilot_run_id,
        audit_id=audit_id,
        request_id=req_id,
        timestamp=now(),
    )


@app.post("/ops/providers/{provider}/probe", response_model=ProviderProbeResponse)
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

    repo.add_audit_event(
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


@app.get("/ops/pilot/runs", response_model=ProviderPilotRunsResponse)
def ops_list_pilot_runs(
    limit: int = Query(50, ge=1, le=200),
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> ProviderPilotRunsResponse:
    runs = repo.list_provider_pilot_runs(limit=limit)
    return ProviderPilotRunsResponse(
        runs=runs,
        count=len(runs),
    )


# ============================================================================
# Phase 6.1: Production Outreach Orchestration & Review Queue Endpoints
# ============================================================================

@app.post("/outreach/orchestrate/dry-run", response_model=OrchestrationDryRunResponse)
def outreach_orchestrate_dry_run(
    payload: OrchestrationDryRunRequest,
    request: Request,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> OrchestrationDryRunResponse:
    actor = actor_info.get("actor", "operator")
    try:
        run = outreach_orchestrator.orchestrate(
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


@app.post("/outreach/orchestrate", response_model=OrchestrationRunResponse)
def outreach_orchestrate(
    payload: OrchestrationTriggerRequest,
    request: Request,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> OrchestrationRunResponse:
    actor = actor_info.get("actor", "operator")
    try:
        run = outreach_orchestrator.orchestrate(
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


@app.get("/outreach/orchestrate/runs", response_model=OrchestrationRunsListResponse)
def list_orchestration_runs(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> OrchestrationRunsListResponse:
    rows = repo.list_orchestration_runs(limit=limit, offset=offset)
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


@app.get("/outreach/orchestrate/runs/{run_id}", response_model=OrchestrationRunResponse)
def get_orchestration_run(
    run_id: str,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> OrchestrationRunResponse:
    try:
        row = repo.get_orchestration_run(run_id)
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


@app.get("/outreach/review-queue", response_model=ReviewQueueListResponse)
def list_review_queue(
    status_filter: str | None = Query(None, alias="status"),
    campaign_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> ReviewQueueListResponse:
    rows = repo.list_review_queue_items(status=status_filter, campaign_id=campaign_id, limit=limit, offset=offset)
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


@app.get("/outreach/review-queue/{item_id}", response_model=ReviewQueueItemResponse)
def get_review_queue_item(
    item_id: str,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> ReviewQueueItemResponse:
    try:
        row = repo.get_review_queue_item(item_id)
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


@app.post("/outreach/review-queue/{item_id}/approve", response_model=ReviewQueueItemResponse)
def approve_review_queue_item(
    item_id: str,
    payload: ReviewQueueDecisionRequest,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.DRAFT_APPROVE)),
) -> ReviewQueueItemResponse:
    actor = actor_info.get("actor", "reviewer")
    try:
        row = repo.get_review_queue_item(item_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="REVIEW_QUEUE_ITEM_NOT_FOUND")

    d = dict(row)
    draft_id = d["draft_id"]
    try:
        draft_row = repo.get_email_draft(draft_id)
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
    recipient_row = repo.get_campaign_recipient(draft["recipient_id"])
    if recipient_row:
        rec_email = recipient_row["email"]
        if repo.is_suppressed(rec_email):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RECIPIENT_SUPPRESSED: Cannot approve draft for suppressed recipient.",
            )

    # Approve draft (sets draft status to 'approved', does NOT send)
    repo.approve_email_draft(draft_id, actor)

    # Update review queue status
    repo.update_review_queue_item_status(item_id, "approved", actor, payload.reason)

    # Record audit
    repo.add_audit_event(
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

    updated_row = repo.get_review_queue_item(item_id)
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


@app.post("/outreach/review-queue/{item_id}/reject", response_model=ReviewQueueItemResponse)
def reject_review_queue_item(
    item_id: str,
    payload: ReviewQueueDecisionRequest,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> ReviewQueueItemResponse:
    actor = actor_info.get("actor", "reviewer")
    try:
        row = repo.get_review_queue_item(item_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="REVIEW_QUEUE_ITEM_NOT_FOUND")

    d = dict(row)
    draft_id = d["draft_id"]

    repo.reject_email_draft(draft_id, actor, payload.reason)
    repo.update_review_queue_item_status(item_id, "rejected", actor, payload.reason)

    repo.add_audit_event(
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

    updated_row = repo.get_review_queue_item(item_id)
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



# --- Leads ---
@app.post("/leads", status_code=status.HTTP_201_CREATED)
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
        lead_id = repo.add_lead(lead_input)
        return {"id": lead_id}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@app.get("/leads", response_model=list[LeadResponse])
def list_leads(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = repo.list_leads(limit=limit, offset=offset)
    return [_lead_row_to_dict(r) for r in rows]


@app.get("/leads/{lead_id}", response_model=LeadResponse)
def get_lead(
    lead_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = repo.get_lead(lead_id)
        return _lead_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="LEAD_NOT_FOUND")


# --- Campaigns ---
@app.post("/campaigns", status_code=status.HTTP_201_CREATED)
def create_campaign(
    item: CampaignCreate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> dict[str, str]:
    cid = repo.add_campaign(name=item.name, market=item.market)
    return {"id": cid}


@app.get("/campaigns", response_model=list[CampaignResponse])
def list_campaigns(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = repo.list_campaigns(limit=limit, offset=offset)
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


@app.get("/campaigns/{campaign_id}", response_model=CampaignResponse)
def get_campaign(
    campaign_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        r = repo.get_campaign(campaign_id)
        return {
            "id": r["id"],
            "name": r["name"],
            "market": r["market"],
            "status": r["status"],
            "created_at": r["created_at"],
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


# --- Drafts ---
@app.post("/drafts/{lead_id}", response_model=DraftResponse, status_code=status.HTTP_201_CREATED)
def create_draft_endpoint(
    lead_id: str,
    campaign_id: str = Query(..., min_length=1),
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        lead = repo.get_lead(lead_id)
        repo.get_campaign(campaign_id)
        score, rationale = score_lead(lead)
        repo.update_lead_score(lead_id, score, rationale)

        language, subjects, body, evidence = build_draft(lead, campaign_id)
        draft_id = repo.create_draft(lead_id, campaign_id, language, subjects, body, evidence)
        draft_row = repo.get_draft(draft_id)
        return _draft_row_to_dict(draft_row)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@app.get("/drafts", response_model=list[DraftResponse])
def list_drafts(
    status_filter: str | None = Query(None, alias="status"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = repo.list_drafts(status=status_filter, limit=limit, offset=offset)
    return [_draft_row_to_dict(r) for r in rows]


@app.get("/drafts/{draft_id}", response_model=DraftResponse)
def get_draft(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = repo.get_draft(draft_id)
        return _draft_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")


@app.patch("/drafts/{draft_id}", response_model=DraftResponse)
def update_draft_endpoint(
    draft_id: str,
    item: DraftUpdateRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        repo.update_draft(
            draft_id=draft_id,
            subjects=item.subjects,
            body=item.body,
            selected_subject=item.selected_subject,
        )
        row = repo.get_draft(draft_id)
        return _draft_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.post("/drafts/{draft_id}/approve")
def approve_draft_endpoint(
    draft_id: str,
    item: DraftApproveRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_APPROVE)),
) -> dict[str, str]:
    try:
        actor = _authenticated_actor(actor_info)
        repo.approve_draft(draft_id, actor)
        return {"status": "approved", "approved_by": actor}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.post("/drafts/{draft_id}/reject")
def reject_draft_endpoint(
    draft_id: str,
    item: DraftRejectRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, str]:
    try:
        actor = _authenticated_actor(actor_info)
        repo.reject_draft(draft_id, actor, item.reason)
        return {"status": "rejected", "actor": actor}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.post("/drafts/{draft_id}/send")
def send_draft_endpoint(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    # Retired: this legacy path skipped the kill switches, validation, approval
    # expiry and idempotency. Live sends go through POST /outreach/execution/execute.
    repo.add_audit_event(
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


# --- Lead Discovery & Qualification ---
@app.post("/discovery/run", response_model=DiscoveryRunExecutionResponse)
def run_discovery_endpoint(
    payload: DiscoveryRunRequest,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> Any:
    endpoint_path = "/discovery/run"
    if idempotency_key:
        cached = idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    actor_name = actor_info.get("actor", "system")
    enforce_rate_limit(actor=actor_name, bucket="discovery", limit=settings.rate_limit_discovery_per_hour, window_seconds=3600)

    import time
    from .repository import now

    start_perf = time.perf_counter()
    start_ts = now()
    run_id = str(uuid4())

    # 1. Create initial DiscoveryRun in 'running' state
    run_entity = DiscoveryRun(
        id=run_id,
        started_at=start_ts,
        status="running",
        adapter_type=payload.adapter_type,
        query=payload.query,
        market=payload.market,
        requested_limit=payload.limit,
        search_depth=payload.search_depth,
        fetch_impressum=payload.fetch_impressum,
        auto_qualify=payload.auto_qualify,
        created_at=start_ts,
    )
    repo.create_discovery_run(run_entity)

    metrics = DiscoveryMetrics()
    max_limit = min(payload.limit, settings.discovery_max_candidates_per_run)

    saved_ids: list[str] = []
    systemic_error = None

    try:
        search_prov = None
        if payload.search_provider:
            search_prov = get_search_provider(payload.search_provider, settings=settings)

        adapter = get_discovery_adapter(
            adapter_type=payload.adapter_type,
            settings=settings,
            search_provider=search_prov,
        )

        if payload.adapter_type == "live":
            candidates = adapter.discover(
                query=payload.query,
                market=payload.market,
                limit=max_limit,
                search_depth=payload.search_depth,
                fetch_impressum=payload.fetch_impressum,
                metrics=metrics,
                dry_run=payload.dry_run,
            )
        else:
            candidates = adapter.discover(
                query=payload.query,
                market=payload.market,
                limit=max_limit,
                metrics=metrics,
            )

        if payload.dry_run:
            for cand in candidates:
                if payload.auto_qualify:
                    # Dry run: count the verdicts only. Candidates are frozen
                    # dataclasses and nothing is persisted, so they are not modified.
                    status_res, _score, _rationale, reason = qualification_engine.qualify_candidate(cand)
                    if status_res == "qualified":
                        metrics.qualified_count += 1
                    else:
                        metrics.add_rejection(reason)
            saved_ids = []
        else:
            for cand in candidates:
                try:
                    cid = repo.add_candidate(cand, run_id=run_id)
                    saved_ids.append(cid)
                    if payload.auto_qualify:
                        status_res, score, rationale, reason = qualification_engine.qualify_candidate(cand)
                        repo.update_candidate_qualification(cid, status_res, score, rationale, reason)
                        if status_res == "qualified":
                            metrics.qualified_count += 1
                        else:
                            metrics.add_rejection(reason)
                            if "DUPLICATE" in reason:
                                metrics.duplicate_count += 1
                except ValueError:
                    # Duplicate candidate in DB
                    metrics.duplicate_count += 1
                    metrics.add_rejection("DUPLICATE_CANDIDATE")

    except Exception as exc:
        systemic_error = str(exc)
        reason_code = str(exc).split(":", 1)[0].strip()
        if isinstance(exc, ValueError) and re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", reason_code):
            # Configuration errors such as SEARCH_API_KEY_REQUIRED are safe,
            # fixed codes; show them so operators know what to fix.
            metrics.add_error(f"SYSTEMIC_FAILURE: {reason_code}")
        else:
            metrics.add_error(f"SYSTEMIC_FAILURE: {type(exc).__name__}")

    end_perf = time.perf_counter()
    duration_ms = int((end_perf - start_perf) * 1000)
    finish_ts = now()

    # Determine deterministic status
    if systemic_error is not None:
        final_status = "failed"
    elif metrics.robots_blocked_count > 0 or metrics.ssrf_blocked_count > 0 or metrics.fetch_error_count > 0 or metrics.timeout_count > 0:
        final_status = "partial"
    else:
        final_status = "completed"

    # Update DiscoveryRun in DB
    try:
        repo.update_discovery_run(
            run_id,
            finished_at=finish_ts,
            status=final_status,
            discovered_count=metrics.discovered_count,
            fetched_count=metrics.fetched_count,
            candidate_count=metrics.candidate_count,
            qualified_count=metrics.qualified_count,
            rejected_count=metrics.rejected_count,
            promoted_count=metrics.promoted_count,
            robots_blocked_count=metrics.robots_blocked_count,
            ssrf_blocked_count=metrics.ssrf_blocked_count,
            fetch_error_count=metrics.fetch_error_count,
            timeout_count=metrics.timeout_count,
            duplicate_count=metrics.duplicate_count,
            rejection_summary=metrics.rejection_summary,
            error_summary=metrics.error_summary,
            duration_ms=duration_ms,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    repo.audit(
        "discovery_dry_run" if payload.dry_run else "discovery_run",
        "discovery_run",
        run_id,
        actor=actor_name,
        adapter_type=payload.adapter_type,
        status=final_status,
        discovered=metrics.discovered_count,
        saved=len(saved_ids),
        qualified=metrics.qualified_count,
        dry_run=payload.dry_run,
    )

    res_dict = {
        "run_id": run_id,
        "status": final_status,
        "adapter_type": payload.adapter_type,
        "query": payload.query,
        "market": payload.market,
        "duration_ms": duration_ms,
        "summary": {
            "discovered": metrics.discovered_count,
            "fetched": metrics.fetched_count,
            "candidates": metrics.candidate_count,
            "qualified": metrics.qualified_count,
            "rejected": metrics.rejected_count,
            "promoted": metrics.promoted_count,
            "robots_blocked": metrics.robots_blocked_count,
            "ssrf_blocked": metrics.ssrf_blocked_count,
            "fetch_errors": metrics.fetch_error_count,
            "timeouts": metrics.timeout_count,
            "duplicates": metrics.duplicate_count,
            "queries_executed": metrics.queries_executed,
            "search_results_received": metrics.search_results_received,
            "unique_urls": metrics.unique_urls,
        },
        "rejection_summary": metrics.rejection_summary,
        "candidates_discovered": metrics.discovered_count,
        "candidates_saved": len(saved_ids),
        "candidates_qualified": metrics.qualified_count,
        "saved_candidate_ids": saved_ids,
        "dry_run": payload.dry_run,
    }

    if idempotency_key:
        req_hash = idempotency_engine.compute_request_hash(payload.model_dump() if hasattr(payload, "model_dump") else payload.dict())
        idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 200, res_dict)

    return res_dict


@app.get("/discovery/runs", response_model=list[DiscoveryRunResponse])
def list_discovery_runs_endpoint(
    status_filter: str | None = Query(None, alias="status"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    if status_filter is not None and status_filter not in {"running", "completed", "partial", "failed"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="INVALID_STATUS_FILTER")
    try:
        rows = repo.list_discovery_runs(limit=limit, offset=offset, status=status_filter)
        return [_discovery_run_row_to_dict(r) for r in rows]
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.get("/discovery/runs/{run_id}", response_model=DiscoveryRunResponse)
def get_discovery_run_endpoint(
    run_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = repo.get_discovery_run(run_id)
        return _discovery_run_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_RUN_NOT_FOUND")


@app.get("/discovery/runs/{run_id}/summary", response_model=DiscoveryRunSummaryResponse)
def get_discovery_run_summary_endpoint(
    run_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        return repo.summarize_discovery_run(run_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_RUN_NOT_FOUND")


@app.get("/discovery/runs/{run_id}/candidates", response_model=RunCandidatesResponse)
def get_run_candidates_endpoint(
    run_id: str,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        counts, rows = repo.get_run_candidates(run_id, limit=limit, offset=offset)
        return {
            "run_id": run_id,
            "candidate_count": counts["total"],
            "qualified_count": counts["qualified"],
            "rejected_count": counts["rejected"],
            "promoted_count": counts["promoted"],
            "candidates": [_candidate_row_to_dict(r) for r in rows],
            "pagination": {
                "limit": limit,
                "offset": offset,
                "total": counts["total"],
            },
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_RUN_NOT_FOUND")


# --- Discovery Jobs ---
@app.post("/discovery/jobs", status_code=status.HTTP_201_CREATED, response_model=DiscoveryJobResponse)
def create_discovery_job_endpoint(
    payload: DiscoveryJobCreate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    job = DiscoveryJob(
        id="",
        name=payload.name,
        query=payload.query,
        market=payload.market,
        adapter_type=payload.adapter_type,
        requested_limit=payload.requested_limit,
        search_depth=payload.search_depth,
        fetch_impressum=payload.fetch_impressum,
        auto_qualify=payload.auto_qualify,
        schedule=payload.schedule,  # type: ignore
        max_runs=payload.max_runs,
        max_retries=payload.max_retries,
    )
    try:
        job_id = repo.create_discovery_job(job)
        row = repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.get("/discovery/jobs", response_model=list[DiscoveryJobResponse])
def list_discovery_jobs_endpoint(
    state: str | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    if state is not None and state not in {"active", "paused", "disabled"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="INVALID_JOB_STATE")
    try:
        rows = repo.list_discovery_jobs(limit=limit, offset=offset, state=state)
        return [_discovery_job_row_to_dict(r) for r in rows]
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.get("/discovery/jobs/{job_id}", response_model=DiscoveryJobResponse)
def get_discovery_job_endpoint(
    job_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")


@app.patch("/discovery/jobs/{job_id}", response_model=DiscoveryJobResponse)
def update_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobUpdate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    try:
        update_data = {k: v for k, v in payload.model_dump().items() if v is not None}
        if update_data:
            repo.update_discovery_job(job_id, **update_data)
        row = repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.post("/discovery/jobs/{job_id}/pause", response_model=DiscoveryJobResponse)
def pause_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobActionRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    actor = _authenticated_actor(actor_info)
    try:
        repo.pause_discovery_job(job_id, actor=actor)
        row = repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.post("/discovery/jobs/{job_id}/resume", response_model=DiscoveryJobResponse)
def resume_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobActionRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    actor = _authenticated_actor(actor_info)
    try:
        repo.resume_discovery_job(job_id, actor=actor)
        row = repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.post("/discovery/jobs/{job_id}/disable", response_model=DiscoveryJobResponse)
def disable_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobActionRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    actor = _authenticated_actor(actor_info)
    try:
        repo.disable_discovery_job(job_id, actor=actor)
        row = repo.get_discovery_job(job_id)
        return _discovery_job_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")


@app.post("/discovery/jobs/{job_id}/claim", response_model=DiscoveryJobClaimResponse)
def claim_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobClaimRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    try:
        claimed = repo.claim_discovery_job(
            job_id,
            worker_id=payload.worker_id,
            lease_seconds=payload.lease_seconds,
        )
        if not claimed:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="JOB_ALREADY_CLAIMED_OR_NOT_ELIGIBLE")
        row = repo.get_discovery_job(job_id)
        return {
            "job_id": job_id,
            "worker_id": payload.worker_id,
            "lease_until": row["lease_until"] or "",
            "claimed": True,
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.post("/discovery/jobs/recover", response_model=DiscoveryJobRecoverResponse)
def recover_discovery_jobs_endpoint(
    payload: DiscoveryJobActionRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    actor = _authenticated_actor(actor_info)
    return repo.recover_expired_job_leases(actor=actor)


@app.get("/discovery/jobs/{job_id}/executions", response_model=list[DiscoveryRunResponse])
def list_job_executions_endpoint(
    job_id: str,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    try:
        rows = repo.list_job_executions(job_id, limit=limit, offset=offset)
        return [_discovery_run_row_to_dict(r) for r in rows]
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")


@app.post("/discovery/jobs/{job_id}/run", response_model=DiscoveryJobRunResponse)
def run_discovery_job_endpoint(
    job_id: str,
    payload: DiscoveryJobActionRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    # Here "actor" is the worker id that must match the job's lease holder (set
    # via /claim), not an approval identity, so the request may name it.
    actor = payload.actor if payload and payload.actor else _authenticated_actor(actor_info)
    try:
        res = execute_discovery_job(
            repo,
            job_id,
            actor=actor,
            trigger="manual",
            adapter_override=discovery_adapter,
            qualification_engine=qualification_engine,
        )
        return res
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DISCOVERY_JOB_NOT_FOUND")
    except ValueError as exc:
        err_str = str(exc)
        if err_str in {"JOB_IS_PAUSED", "JOB_IS_DISABLED", "JOB_ALREADY_RUNNING", "JOB_MAX_RUNS_REACHED", "JOB_CLAIM_FAILED"}:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=err_str)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err_str)



@app.post("/discovery/candidates", status_code=status.HTTP_201_CREATED, response_model=DiscoveryCandidateResponse)
def create_candidate_endpoint(
    item: CandidateCreate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DISCOVERY_RUN)),
) -> dict[str, Any]:
    evidence_models = [
        Evidence(source_url=e.source_url, excerpt=e.excerpt, field=e.field)
        for e in item.evidence
    ]
    cand = DiscoveryCandidate(
        id="",
        company_name=item.company_name,
        website_url=item.website_url,
        market=item.market,
        sector=item.sector,
        contact_email=item.contact_email,
        contact_name=item.contact_name,
        website_languages=item.website_languages,
        audience_language=item.audience_language,
        evidence=evidence_models,
        discovery_source=item.discovery_source,
    )
    try:
        cid = repo.add_candidate(cand)
        if item.auto_qualify:
            status_res, score, rationale, reason = qualification_engine.qualify_candidate(cand)
            repo.update_candidate_qualification(cid, status_res, score, rationale, reason)
        row = repo.get_candidate(cid)
        return _candidate_row_to_dict(row)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@app.get("/discovery/candidates/summary", response_model=CandidateReviewWorkspaceSummary)
def get_candidates_summary_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.CANDIDATE_REVIEW)),
) -> dict[str, Any]:
    return repo.summarize_candidates()


@app.get("/discovery/candidates", response_model=list[DiscoveryCandidateResponse])
def list_candidates_endpoint(
    status_filter: str | None = Query(None, alias="status"),
    qualification_status: str | None = Query(None),
    market: str | None = Query(None),
    discovery_source: str | None = Query(None),
    minimum_score: int | None = Query(None, alias="minimum_score", ge=0, le=100),
    maximum_score: int | None = Query(None, alias="maximum_score", ge=0, le=100),
    has_email: bool | None = Query(None),
    has_evidence: bool | None = Query(None),
    website: str | None = Query(None),
    email: str | None = Query(None),
    run_id: str | None = Query(None),
    discovery_run_id: str | None = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    sort_by: str = Query("score"),
    sort_direction: str = Query("desc"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.CANDIDATE_REVIEW)),
) -> list[dict[str, Any]]:
    try:
        rows = repo.list_candidates(
            status=status_filter,
            qualification_status=qualification_status,
            market=market,
            discovery_source=discovery_source,
            minimum_score=minimum_score,
            maximum_score=maximum_score,
            has_email=has_email,
            has_evidence=has_evidence,
            website=website,
            email=email,
            run_id=run_id,
            discovery_run_id=discovery_run_id,
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            sort_direction=sort_direction,
        )
        return [_candidate_row_to_dict(r) for r in rows]
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.get("/discovery/candidates/{candidate_id}", response_model=DiscoveryCandidateResponse)
def get_candidate_endpoint(
    candidate_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CANDIDATE_REVIEW)),
) -> dict[str, Any]:
    try:
        row = repo.get_candidate(candidate_id)
        repo.audit(
            "candidate_reviewed",
            "candidate",
            candidate_id,
            actor=actor_info.get("actor", "operator"),
            status=row["status"],
            score=row["score"],
        )
        return _candidate_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CANDIDATE_NOT_FOUND")


@app.post("/discovery/candidates/{candidate_id}/qualify", response_model=CandidateQualifyResponse)
def qualify_candidate_endpoint(
    candidate_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CANDIDATE_REVIEW)),
) -> dict[str, Any]:
    try:
        cand_row = repo.get_candidate(candidate_id)
        prev_status = cand_row["status"]
        status_res, score, rationale, reason = qualification_engine.qualify_candidate(cand_row)
        repo.update_candidate_qualification(candidate_id, status_res, score, rationale, reason)
        return {
            "candidate_id": candidate_id,
            "previous_status": prev_status,
            "new_status": status_res,
            "status": status_res,
            "score": score,
            "score_rationale": rationale,
            "qualification_reason": reason,
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CANDIDATE_NOT_FOUND")


@app.post("/discovery/candidates/{candidate_id}/reject", response_model=DiscoveryCandidateResponse)
def reject_candidate_endpoint(
    candidate_id: str,
    payload: CandidateRejectRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CANDIDATE_REVIEW)),
) -> dict[str, Any]:
    try:
        repo.reject_candidate(candidate_id, actor=_authenticated_actor(actor_info), reason=payload.reason)
        row = repo.get_candidate(candidate_id)
        return _candidate_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CANDIDATE_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.post("/discovery/candidates/{candidate_id}/promote", response_model=CandidatePromoteResponse)
def promote_candidate_endpoint(
    candidate_id: str,
    payload: CandidatePromoteRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.LEAD_MANAGE)),
) -> dict[str, str]:
    try:
        lead_id = repo.promote_candidate_to_lead(candidate_id, actor=_authenticated_actor(actor_info))
        return {"lead_id": lead_id, "candidate_id": candidate_id, "status": "promoted"}
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CANDIDATE_NOT_FOUND")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.post("/discovery/candidates/promote-all", response_model=BatchPromoteResponse)
def promote_all_candidates_endpoint(
    payload: BulkPromoteRequest = BulkPromoteRequest(),
    actor_info: dict[str, str] = Depends(require_permission(Permission.LEAD_MANAGE)),
) -> dict[str, Any]:
    return repo.bulk_promote_candidates(
        actor=_authenticated_actor(actor_info),
        limit=payload.limit,
        candidate_ids=payload.candidate_ids,
    )



# --- Recipient opt-out (public, token-bound) ---
def _unsubscribe_page(title: str, message: str, form_token: str | None = None, status_code: int = 200) -> HTMLResponse:
    form = ""
    if form_token:
        form = (
            f'<form method="post" action="/unsubscribe?t={html.escape(urllib.parse.quote(form_token))}">'
            '<button type="submit">Abmelden / Unsubscribe</button></form>'
        )
    body = (
        "<!DOCTYPE html><html lang=\"de\"><head><meta charset=\"utf-8\">"
        "<meta name=\"robots\" content=\"noindex\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(title)}</title>"
        "<style>body{font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto;padding:0 1rem;"
        "color:#1f2937}button{padding:.6rem 1.2rem;font-size:1rem;cursor:pointer}</style></head><body>"
        f"<h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>{form}</body></html>"
    )
    return HTMLResponse(content=body, status_code=status_code)


@app.get("/unsubscribe", include_in_schema=False)
def unsubscribe_confirm_page(t: str = Query("", max_length=512)) -> HTMLResponse:
    # GET only shows a confirmation button: mail scanners that prefetch links
    # must not unsubscribe anyone. The POST below performs the opt-out.
    email = verify_unsubscribe_token(t, settings.unsubscribe_secret)
    if not email:
        return _unsubscribe_page("Link ungültig / Invalid link", "Dieser Abmeldelink ist ungültig. This unsubscribe link is not valid.", status_code=400)
    return _unsubscribe_page(
        "Abmelden / Unsubscribe",
        f"{email} wird keine weiteren Nachrichten von Naturwell Healthcare erhalten. "
        f"{email} will not receive further messages from Naturwell Healthcare.",
        form_token=t,
    )


@app.post("/unsubscribe", include_in_schema=False)
def unsubscribe_execute(t: str = Query("", max_length=512)) -> HTMLResponse:
    # Serves both the confirmation form and RFC 8058 one-click POSTs from mail clients.
    email = verify_unsubscribe_token(t, settings.unsubscribe_secret)
    if not email:
        return _unsubscribe_page("Link ungültig / Invalid link", "Dieser Abmeldelink ist ungültig. This unsubscribe link is not valid.", status_code=400)
    if not repo.is_suppressed(email):
        repo.add_suppression(email, "unsubscribe_link", "recipient")
    return _unsubscribe_page(
        "Abgemeldet / Unsubscribed",
        "Sie erhalten keine weiteren Nachrichten von uns. You will not receive further messages from us.",
    )


# --- Suppressions ---
@app.post("/suppressions", status_code=status.HTTP_201_CREATED)
def create_suppression(
    item: SuppressionCreate,
    actor_info: dict[str, str] = Depends(require_permission(Permission.LEAD_MANAGE)),
) -> dict[str, str]:
    try:
        repo.add_suppression(item.email, item.reason, _authenticated_actor(actor_info))
        return {"status": "suppressed", "email": item.email.lower()}
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.get("/suppressions", response_model=list[SuppressionResponse])
def list_suppressions(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = repo.list_suppressions(limit=limit, offset=offset)
    return [{"email": r["email"], "reason": r["reason"], "created_at": r["created_at"]} for r in rows]


@app.delete("/suppressions/{email}")
def delete_suppression(
    email: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    removed = repo.remove_suppression(email, actor=actor_info.get("actor", "admin"))
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="SUPPRESSION_NOT_FOUND")
    return {"status": "removed", "email": email.lower()}


# --- Logs & Monitoring ---
@app.get("/audit-logs", response_model=list[AuditLogResponse])
@app.get("/audit-log", response_model=list[AuditLogResponse])
def list_audit_logs(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    action: str | None = None,
    entity_type: str | None = None,
    actor: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = repo.list_audit_logs(
        limit=limit,
        offset=offset,
        action=action,
        entity_type=entity_type,
        actor=actor,
        start_date=start_date,
        end_date=end_date,
    )
    return [
        {
            "id": r["id"],
            "action": r["action"],
            "entity_type": r["entity_type"],
            "entity_id": r["entity_id"],
            "actor": r["actor"],
            "details": json.loads(r["details"]) if r["details"] else {},
            "created_at": r["created_at"],
            "request_id": r["request_id"] if "request_id" in r.keys() else None,
        }
        for r in rows
    ]


@app.get("/send-logs", response_model=list[SendLogResponse])
def list_send_logs(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = repo.list_send_logs(limit=limit, offset=offset)
    return [
        {
            "id": r["id"],
            "draft_id": r["draft_id"],
            "lead_id": r["lead_id"],
            "recipient": r["recipient"],
            "mode": r["mode"],
            "status": r["status"],
            "error_code": r["error_code"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


# --- SMTP Diagnostics (No Live Email Sending) ---
@app.post("/smtp/verify")
def verify_smtp_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    return mailer.verify_smtp()


@app.post("/smtp/send-internal-test")
def internal_test_endpoint(
    actor_info: dict[str, str] = Depends(require_permission(Permission.SYSTEM_ADMIN)),
) -> dict[str, Any]:
    return mailer.send_internal_test()


# ============================================================================
# Phase 4.2: Outreach Campaign Management & Draft Review Studio Endpoints
# ============================================================================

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


# --- Campaign Endpoints ---

@app.post("/outreach/campaigns", response_model=OutreachCampaignResponse, status_code=status.HTTP_201_CREATED)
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
        cached = idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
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
        repo.create_outreach_campaign(camp, payload.lead_ids)
        row = repo.get_outreach_campaign(camp_id)
        res_dict = _outreach_campaign_row_to_dict(row)
        if idempotency_key:
            req_hash = idempotency_engine.compute_request_hash(payload.model_dump() if hasattr(payload, "model_dump") else payload.dict())
            idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 201, res_dict)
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


@app.get("/outreach/campaigns", response_model=list[OutreachCampaignResponse])
def list_campaigns_endpoint(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status: str | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    rows = repo.list_outreach_campaigns(limit=limit, offset=offset, status=status)
    return [_outreach_campaign_row_to_dict(r) for r in rows]


@app.get("/outreach/campaigns/{campaign_id}", response_model=OutreachCampaignResponse)
def get_campaign_endpoint(
    campaign_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = repo.get_outreach_campaign(campaign_id)
        return _outreach_campaign_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


@app.patch("/outreach/campaigns/{campaign_id}", response_model=OutreachCampaignResponse)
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
        row = repo.update_outreach_campaign(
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


@app.post("/outreach/campaigns/{campaign_id}/status", response_model=OutreachCampaignResponse)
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
        row = repo.change_outreach_campaign_status(campaign_id, payload.status, actor)
        return _outreach_campaign_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@app.get("/outreach/campaigns/{campaign_id}/summary", response_model=CampaignSummaryResponse)
def get_campaign_summary_endpoint(
    campaign_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        return repo.get_outreach_campaign_summary(campaign_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


@app.get("/outreach/campaigns/{campaign_id}/recipients", response_model=list[CampaignRecipientResponse])
def list_campaign_recipients_endpoint(
    campaign_id: str,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status: str | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    try:
        rows = repo.list_campaign_recipients(campaign_id, limit=limit, offset=offset, status=status)
        return [_campaign_recipient_row_to_dict(r) for r in rows]
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


@app.get("/outreach/campaigns/{campaign_id}/drafts", response_model=list[EmailDraftResponse])
def list_campaign_drafts_endpoint(
    campaign_id: str,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status: str | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    try:
        rows = repo.list_email_drafts(campaign_id, limit=limit, offset=offset, status=status)
        return [_email_draft_row_to_dict(r) for r in rows]
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")


# --- Draft Review Endpoints ---

@app.get("/outreach/drafts/{draft_id}", response_model=EmailDraftResponse)
def get_email_draft_endpoint(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> dict[str, Any]:
    try:
        row = repo.get_email_draft(draft_id)
        return _email_draft_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")


@app.patch("/outreach/drafts/{draft_id}", response_model=EmailDraftResponse)
def update_email_draft_endpoint(
    draft_id: str,
    payload: EmailDraftUpdateRequest,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        row = repo.update_email_draft(
            draft_id=draft_id,
            subject=payload.subject,
            selected_subject=payload.selected_subject,
            body_text=payload.body_text,
            change_summary=payload.change_summary,
            actor=_authenticated_actor(actor_info),
        )
        if row["validation_status"] == "pending":
            # Edited text must pass the hallucination guard again before it can be sent.
            revalidate_email_draft(repo, draft_id)
            row = repo.get_email_draft(draft_id)
        return _email_draft_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@app.get("/outreach/drafts/{draft_id}/versions", response_model=list[EmailDraftVersionResponse])
def list_draft_versions_endpoint(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.AUDIT_READ)),
) -> list[dict[str, Any]]:
    try:
        rows = repo.list_email_draft_versions(draft_id)
        return [_email_draft_version_row_to_dict(r) for r in rows]
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")


@app.post("/outreach/drafts/{draft_id}/approve", response_model=EmailDraftResponse)
def approve_email_draft_endpoint(
    draft_id: str,
    payload: EmailDraftApproveRequest | None = None,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_APPROVE)),
) -> Any:
    endpoint_path = f"/outreach/drafts/{draft_id}/approve"
    if idempotency_key:
        cached = idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    try:
        actor = _authenticated_actor(actor_info)
        row = repo.approve_email_draft(draft_id, actor)
        res_dict = _email_draft_row_to_dict(row)
        if idempotency_key:
            req_hash = idempotency_engine.compute_request_hash({"draft_id": draft_id, "actor": actor})
            idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 200, res_dict)
        return res_dict
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@app.post("/outreach/drafts/{draft_id}/reject", response_model=EmailDraftResponse)
def reject_email_draft_endpoint(
    draft_id: str,
    payload: EmailDraftRejectRequest | None = None,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        actor = _authenticated_actor(actor_info)
        reason = payload.reason if payload and payload.reason else "REJECTED_BY_OPERATOR"
        row = repo.reject_email_draft(draft_id, actor, reason)
        return _email_draft_row_to_dict(row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@app.post("/outreach/drafts/{draft_id}/simulate-send", response_model=EmailDraftSimulateResponse)
def simulate_send_draft_endpoint(
    draft_id: str,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.SIMULATE_SEND)),
) -> Any:
    endpoint_path = f"/outreach/drafts/{draft_id}/simulate-send"
    if idempotency_key:
        cached = idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    actor_name = actor_info.get("actor", "operator")
    enforce_rate_limit(actor=actor_name, bucket="simulation", limit=settings.rate_limit_simulation_per_minute, window_seconds=60)

    try:
        res = repo.simulate_send_email_draft(draft_id, actor=actor_name)
        if idempotency_key:
            req_hash = idempotency_engine.compute_request_hash({"draft_id": draft_id, "actor": actor_name})
            idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 200, res)
        return res
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@app.post("/outreach/campaigns/{campaign_id}/generate-drafts", response_model=CampaignGenerateDraftsResponse)
def generate_campaign_drafts_endpoint(
    campaign_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> dict[str, Any]:
    try:
        generated, processed = generate_campaign_drafts(repo, campaign_id)
        return {
            "campaign_id": campaign_id,
            "drafts_generated_count": generated,
            "recipients_processed": processed,
        }
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@app.post("/outreach/campaigns/{campaign_id}/simulate-approved", response_model=CampaignSimulateApprovedResponse)
def simulate_approved_campaign_drafts_endpoint(
    campaign_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.SIMULATE_SEND)),
) -> dict[str, Any]:
    try:
        repo.get_outreach_campaign(campaign_id)
        drafts = repo.list_email_drafts(campaign_id, limit=200, status="approved")
        results: list[dict[str, Any]] = []
        for d in drafts:
            try:
                sim_res = repo.simulate_send_email_draft(d["id"], actor=actor_info.get("actor", "operator"))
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


# ============================================================================
# Phase 4.3: AI Outreach Intelligence Engine Endpoints
# ============================================================================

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


def _extract_lead_evidence_list(lead: Any) -> list[Evidence]:
    raw_evidence = lead["evidence"] if isinstance(lead, dict) or hasattr(lead, "__getitem__") else getattr(lead, "evidence", [])
    if isinstance(raw_evidence, str):
        try:
            evidence_dicts = json.loads(raw_evidence)
        except Exception:
            evidence_dicts = []
    elif isinstance(raw_evidence, list):
        evidence_dicts = [e.__dict__ if hasattr(e, "__dict__") else e for e in raw_evidence]
    else:
        evidence_dicts = []
    return [Evidence(**item) for item in evidence_dicts]


@app.post("/outreach/drafts/{draft_id}/generate-ai", response_model=AIGenerationRecordResponse)
def generate_ai_draft_endpoint(
    draft_id: str,
    payload: AIGenerateRequest | None = None,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> Any:
    endpoint_path = f"/outreach/drafts/{draft_id}/generate-ai"
    if idempotency_key:
        cached = idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    actor_name = actor_info.get("actor", "operator")
    enforce_rate_limit(actor=actor_name, bucket="ai", limit=settings.rate_limit_ai_per_minute, window_seconds=60)

    try:
        draft = repo.get_email_draft(draft_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    if draft["status"] in ("approved", "simulated"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"CANNOT_REGENERATE_FINALIZED_DRAFT: Draft status is {draft['status']}",
        )

    # Check generation rate limits
    gen_count = repo.count_ai_generations_for_draft(draft_id)
    if gen_count >= settings.max_ai_generations_per_draft:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"AI_GENERATION_LIMIT_EXCEEDED: Maximum of {settings.max_ai_generations_per_draft} AI generations allowed per draft.",
        )

    campaign = repo.get_outreach_campaign(draft["campaign_id"])
    recipient = repo.get_campaign_recipient(draft["recipient_id"])
    lead = repo.get_lead(draft["lead_id"])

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
    gen_result = ai_provider.generate_outreach(gen_request)
    finished_at = now()

    # Persist updated draft content
    selected_subject = gen_result.subject_variants[0] if gen_result.subject_variants else draft["subject"]
    repo.update_email_draft(
        draft_id=draft_id,
        subject=selected_subject,
        selected_subject=selected_subject,
        body_text=gen_result.body_text,
        change_summary=f"AI Generation ({gen_result.provider} - Prompt {gen_result.prompt_version})",
        actor=actor_name,
        force_new_version=True,
    )

    # Update subject_variants and personalization_context in drafts table
    conn = repo._connection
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
    repo.create_ai_generation_record(record)
    saved_row = repo.get_ai_generation_record(rec_id)
    res_dict = _ai_generation_row_to_dict(saved_row)

    if idempotency_key:
        req_hash = idempotency_engine.compute_request_hash(payload.model_dump() if payload and hasattr(payload, "model_dump") else {})
        idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 200, res_dict)

    return res_dict


@app.post("/outreach/drafts/{draft_id}/validate", response_model=ValidationResultResponse)
def validate_draft_endpoint(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        draft = repo.get_email_draft(draft_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    campaign = repo.get_outreach_campaign(draft["campaign_id"])
    lead = repo.get_lead(draft["lead_id"])
    evidence_list = _extract_lead_evidence_list(lead)

    val_res = validate_generated_draft(
        subject=draft["subject"],
        body_text=draft["body_text"],
        verified_evidence=evidence_list,
        lead=lead,
        campaign=campaign,
    )

    repo.update_email_draft_validation(draft_id, val_res.validation_status, val_res.issues)

    return {
        "is_valid": val_res.is_valid,
        "validation_status": val_res.validation_status,
        "issues": val_res.issues,
        "confidence_score": val_res.confidence_score,
    }


@app.get("/outreach/drafts/{draft_id}/generation", response_model=AIGenerationRecordResponse)
def get_draft_generation_endpoint(
    draft_id: str,
    actor_info: dict[str, str] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> dict[str, Any]:
    try:
        repo.get_email_draft(draft_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    row = repo.get_latest_ai_generation_for_draft(draft_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="NO_AI_GENERATION_FOR_DRAFT")
    return _ai_generation_row_to_dict(row)


@app.post("/outreach/campaigns/{campaign_id}/generate-ai", response_model=CampaignAIGenerateResponse)
def generate_campaign_ai_drafts_endpoint(
    campaign_id: str,
    payload: AIGenerateRequest | None = None,
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    actor_info: dict[str, str] = Depends(require_permission(Permission.CAMPAIGN_MANAGE)),
) -> Any:
    endpoint_path = f"/outreach/campaigns/{campaign_id}/generate-ai"
    if idempotency_key:
        cached = idempotency_engine.get_cached_response(idempotency_key, endpoint_path)
        if cached:
            return JSONResponse(status_code=cached["status_code"], content=cached["body"], headers={"X-Idempotent-Replay": "true"})

    actor_name = actor_info.get("actor", "operator")
    enforce_rate_limit(actor=actor_name, bucket="ai", limit=settings.rate_limit_ai_per_minute, window_seconds=60)

    try:
        campaign = repo.get_outreach_campaign(campaign_id)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CAMPAIGN_NOT_FOUND")

    camp_gen_count = repo.count_ai_generations_for_campaign(campaign_id)
    if camp_gen_count >= settings.max_ai_generations_per_campaign:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"CAMPAIGN_AI_GENERATION_LIMIT_EXCEEDED: Maximum of {settings.max_ai_generations_per_campaign} generations per campaign.",
        )

    drafts = repo.list_email_drafts(campaign_id, limit=settings.max_ai_generations_per_campaign)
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
        req_hash = idempotency_engine.compute_request_hash(payload.model_dump() if payload and hasattr(payload, "model_dump") else {})
        idempotency_engine.store_response(idempotency_key, endpoint_path, req_hash, 200, res_dict)

    return res_dict


@app.post("/outreach/execution/simulate", response_model=SimulationResponse)
def simulate_execution(
    payload: SimulationRequest,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.DRAFT_EDIT)),
) -> SimulationResponse:
    actor = actor_info.get("actor", "operator")
    draft_id = payload.draft_id
    
    # Initialize eligibility engine
    engine = ExecutionEligibilityEngine(repo, settings)
    result = engine.check_eligibility(draft_id, simulation_only=True)
    
    # Load details for intent creation
    try:
        draft_row = repo.get_email_draft(draft_id)
        draft = dict(draft_row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    # Final suppression check immediately before intent creation
    recipient_row = repo.get_campaign_recipient(draft["recipient_id"])
    rec_email = recipient_row["email"] if recipient_row else ""
    is_suppressed = repo.is_suppressed(rec_email)
    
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
    
    intent_row, created = repo.get_or_create_execution_intent(intent)
    db_intent = dict(intent_row)
    
    # If newly created, record audit events
    if created:
        if db_intent["status"] == "simulated":
            repo.add_audit_event(
                action="execution_simulated",
                entity_type="execution_intent",
                entity_id=db_intent["id"],
                actor=actor,
                details={"draft_id": draft_id, "estimated_cost": est_cost},
            )
        else:
            repo.add_audit_event(
                action="execution_blocked",
                entity_type="execution_intent",
                entity_id=db_intent["id"],
                actor=actor,
                details={"draft_id": draft_id, "blocking_reasons": blocking_reasons},
            )
            if "SUPPRESSION_ACTIVE" in blocking_reasons:
                repo.add_audit_event(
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


@app.post("/outreach/execution/execute", response_model=ExecutionResponse)
def execute_outreach(
    payload: ExecutionRequest,
    actor_info: dict[str, Any] = Depends(require_permission(Permission.DRAFT_APPROVE)),
) -> ExecutionResponse:
    actor = actor_info.get("actor", "operator")
    draft_id = payload.draft_id
    
    # Initialize eligibility engine
    engine = ExecutionEligibilityEngine(repo, settings)
    result = engine.check_eligibility(draft_id, simulation_only=False)
    
    try:
        draft_row = repo.get_email_draft(draft_id)
        draft = dict(draft_row)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DRAFT_NOT_FOUND")

    recipient_row = repo.get_campaign_recipient(draft["recipient_id"])
    rec_email = recipient_row["email"] if recipient_row else ""
    is_suppressed = repo.is_suppressed(rec_email)
    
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
    
    intent_row, created = repo.get_or_create_execution_intent(intent)
    db_intent = dict(intent_row)
    
    if created:
        if db_intent["status"] == "blocked":
            action = "execution_disabled" if error_code in ("EXECUTION_DISABLED", "SEND_KILL_SWITCH_ACTIVE") else "execution_blocked"
            repo.add_audit_event(
                action=action,
                entity_type="execution_intent",
                entity_id=db_intent["id"],
                actor=actor,
                details={"draft_id": draft_id, "error_code": error_code, "blocking_reasons": blocking_reasons},
            )
            if error_code == "SUPPRESSION_ACTIVE":
                repo.add_audit_event(
                    action="suppression_blocked",
                    entity_type="execution_intent",
                    entity_id=db_intent["id"],
                    actor=actor,
                    details={"draft_id": draft_id, "email": rec_email},
                )
        else:
            repo.add_audit_event(
                action="execution_eligible",
                entity_type="execution_intent",
                entity_id=db_intent["id"],
                actor=actor,
                details={"draft_id": draft_id},
            )
            
    if db_intent["status"] in ("eligible", "created"):
        mailer = OutboundMailer(repo, settings)
        try:
            repo.update_execution_intent_status(db_intent["id"], "eligible")
            result_dict = mailer.execute_intent(db_intent["id"])
            
            return ExecutionResponse(
                intent_id=db_intent["id"],
                status=result_dict.get("status", "executed"),
                estimated_cost=est_cost,
                provider="hostinger",
                error_code=result_dict.get("error_code")
            )
        except ValueError as val_err:
            repo.update_execution_intent_status(
                db_intent["id"],
                status="failed",
                error_code=str(val_err)
            )
            repo.add_audit_event(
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


@app.get("/outreach/execution/intents", response_model=ExecutionIntentsResponse)
def list_execution_intents(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    actor_info: dict[str, Any] = Depends(require_permission(Permission.AUDIT_READ)),
) -> ExecutionIntentsResponse:
    rows = repo.list_execution_intents(limit=limit, offset=offset)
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


