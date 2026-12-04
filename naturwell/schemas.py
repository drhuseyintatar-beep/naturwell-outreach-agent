from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


class EvidenceSchema(BaseModel):
    source_url: str
    excerpt: str
    field: Literal["company", "service", "audience", "language", "contact"]


class LeadCreate(BaseModel):
    company_name: str = Field(..., min_length=1)
    website_url: str = Field(..., min_length=3)
    market: str = "DE"
    sector: str = Field(..., min_length=1)
    contact_email: str | None = None
    contact_name: str | None = None
    website_languages: list[str] = Field(default_factory=list)
    audience_language: str | None = None
    evidence: list[EvidenceSchema] = Field(default_factory=list)


class LeadResponse(BaseModel):
    id: str
    company_name: str
    website_url: str
    website_key: str
    market: str
    sector: str
    contact_email: str | None = None
    contact_name: str | None = None
    website_languages: list[str] = Field(default_factory=list)
    audience_language: str | None = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    score: int | None = None
    score_rationale: list[str] = Field(default_factory=list)
    status: str
    created_at: str


class CampaignCreate(BaseModel):
    name: str = Field(..., min_length=1)
    market: str = "DE"


class CampaignResponse(BaseModel):
    id: str
    name: str
    market: str
    status: str
    created_at: str


class DraftResponse(BaseModel):
    id: str
    lead_id: str
    campaign_id: str
    language: str
    subjects: list[str]
    selected_subject: str | None = None
    body: str
    evidence: list[dict[str, Any]]
    status: str
    score: int | None = None
    score_rationale: list[str] = Field(default_factory=list)
    approved_by: str | None = None
    approved_at: str | None = None
    rejection_reason: str | None = None
    created_at: str


class DraftUpdateRequest(BaseModel):
    selected_subject: str | None = None
    body: str | None = None
    subjects: list[str] | None = None


class DraftApproveRequest(BaseModel):
    actor: str = Field(..., min_length=1)


class DraftRejectRequest(BaseModel):
    actor: str = Field(..., min_length=1)
    reason: str | None = None


class SuppressionCreate(BaseModel):
    email: str = Field(..., min_length=3)
    reason: str = "opt_out"
    actor: str = "operator"


class SuppressionResponse(BaseModel):
    email: str
    reason: str
    created_at: str


class ErrorDetail(BaseModel):
    code: str
    message: str
    request_id: str


class ErrorEnvelope(BaseModel):
    error: ErrorDetail


class AuditLogResponse(BaseModel):
    id: str
    action: str
    entity_type: str
    entity_id: str
    actor: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    request_id: str | None = None


class PaginatedAuditLogResponse(BaseModel):
    items: list[AuditLogResponse]
    total_count: int
    limit: int
    offset: int


class SendLogResponse(BaseModel):
    id: str
    draft_id: str | None = None
    lead_id: str | None = None
    recipient: str
    mode: str
    status: str
    error_code: str | None = None
    created_at: str


class HealthResponse(BaseModel):
    service: str
    status: str = "healthy"
    version: str = "2.0.0"
    test_mode: bool
    require_human_approval: bool
    database: str
    timestamp: str | None = None


class LivenessResponse(BaseModel):
    status: str = "alive"
    service: str = "naturwell-outreach-agent"
    timestamp: str
    uptime_seconds: int = 0


class ReadinessResponse(BaseModel):
    status: str = "ready"
    database: str
    integrity: str
    reason: str = "READY"
    timestamp: str
    table_count: int = 0


class ConfigResponse(BaseModel):
    configuration: dict[str, Any]


class MetricsSummaryResponse(BaseModel):
    discovery: dict[str, Any]
    outreach: dict[str, Any]
    ai_intelligence: dict[str, Any]
    observability: dict[str, Any]


class BackupResponse(BaseModel):
    status: str
    backup_path: str
    timestamp: str


class DbCheckResponse(BaseModel):
    status: str
    integrity_check: list[str]
    foreign_key_violations: list[Any]
    table_count: int
    tables: list[str]


# --- Discovery Schemas ---
class DiscoveryRunRequest(BaseModel):
    adapter_type: Literal["mock", "live"] = "mock"
    search_provider: str | None = None
    query: str = Field("medical coordination", min_length=1)
    market: str = "DE"
    limit: int = Field(10, ge=1, le=50)
    search_depth: int = Field(1, ge=1, le=3)
    fetch_impressum: bool = True
    auto_qualify: bool = True
    dry_run: bool = False


class CandidateCreate(BaseModel):
    company_name: str = Field(..., min_length=1)
    website_url: str = Field(..., min_length=3)
    market: str = "DE"
    sector: str = Field(..., min_length=1)
    contact_email: str | None = None
    contact_name: str | None = None
    website_languages: list[str] = Field(default_factory=list)
    audience_language: str | None = None
    evidence: list[EvidenceSchema] = Field(default_factory=list)
    discovery_source: str = "manual_research"
    auto_qualify: bool = True


class ReviewSummary(BaseModel):
    score: int
    qualification_status: str
    evidence_count: int
    has_contact_email: bool
    has_company_name: bool
    has_website: bool
    review_ready: bool


class QualificationRationaleChecks(BaseModel):
    valid_website: bool = True
    valid_email: bool = True
    not_duplicate: bool = True
    not_suppressed: bool = True
    has_evidence: bool = True


class QualificationRationale(BaseModel):
    score: int
    threshold: int = 50
    reason: str = ""
    score_rationale: list[str] = Field(default_factory=list)
    checks: QualificationRationaleChecks = Field(default_factory=QualificationRationaleChecks)


class CandidateReviewWorkspaceSummary(BaseModel):
    total: int = 0
    pending: int = 0
    qualified: int = 0
    rejected: int = 0
    promoted: int = 0
    ready_for_review: int = 0
    has_contact_email_count: int = 0
    has_evidence_count: int = 0
    score_distribution: dict[str, int] = Field(default_factory=dict)
    queue_distribution: dict[str, int] = Field(default_factory=dict)


class DiscoveryCandidateResponse(BaseModel):
    id: str
    candidate_id: str | None = None
    company_name: str
    website_url: str
    website: str | None = None
    website_key: str
    market: str
    sector: str
    contact_email: str | None = None
    email: str | None = None
    contact_name: str | None = None
    website_languages: list[str] = Field(default_factory=list)
    audience_language: str | None = None
    language: str | None = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    discovery_source: str
    discovery_run_id: str | None = None
    score: int | None = None
    score_rationale: list[str] = Field(default_factory=list)
    status: str
    qualification_status: str | None = None
    qualification_reason: str | None = None
    promoted_lead_id: str | None = None
    discovered_at: str
    created_at: str
    updated_at: str | None = None
    review_summary: ReviewSummary | None = None
    qualification_rationale: QualificationRationale | None = None


class CandidateQualifyResponse(BaseModel):
    candidate_id: str
    previous_status: str
    new_status: str
    status: str
    score: int
    score_rationale: list[str] = Field(default_factory=list)
    qualification_reason: str


class CandidatePromoteRequest(BaseModel):
    actor: str = Field("operator", min_length=1)


class CandidatePromoteResponse(BaseModel):
    candidate_id: str
    lead_id: str
    status: str = "promoted"


class CandidateRejectRequest(BaseModel):
    actor: str = Field("operator", min_length=1)
    reason: str = Field("NOT_RELEVANT", min_length=1)


class BulkPromoteRequest(BaseModel):
    actor: str = Field("operator", min_length=1)
    limit: int = Field(100, ge=1, le=100)
    candidate_ids: list[str] | None = None


class BatchPromoteResponse(BaseModel):
    requested: int = 0
    promoted: int = 0
    skipped: int = 0
    rejected: int = 0
    failed: int = 0
    errors: int = 0
    promoted_leads: list[dict[str, str]] = Field(default_factory=list)
    promoted_candidate_ids: list[str] = Field(default_factory=list)
    skipped_candidate_ids: list[str] = Field(default_factory=list)
    reasons: dict[str, int] = Field(default_factory=dict)
    promoted_count: int = 0  # backward compatibility


class DiscoveryRunSummary(BaseModel):
    discovered: int = 0
    fetched: int = 0
    candidates: int = 0
    qualified: int = 0
    rejected: int = 0
    promoted: int = 0
    robots_blocked: int = 0
    ssrf_blocked: int = 0
    fetch_errors: int = 0
    timeouts: int = 0
    duplicates: int = 0
    queries_executed: int = 0
    search_results_received: int = 0
    unique_urls: int = 0


class DiscoveryRunSummaryResponse(BaseModel):
    run_id: str
    status: str
    adapter_type: str
    query: str
    market: str
    started_at: str
    finished_at: str | None = None
    duration_ms: int = 0
    summary: DiscoveryRunSummary
    rejection_summary: dict[str, int] = Field(default_factory=dict)
    error_summary: dict[str, int] = Field(default_factory=dict)
    candidate_status_distribution: dict[str, int] = Field(default_factory=dict)


class DiscoveryRunResponse(BaseModel):
    id: str
    started_at: str
    finished_at: str | None = None
    status: str
    adapter_type: str
    query: str
    market: str
    requested_limit: int
    search_depth: int
    fetch_impressum: bool
    auto_qualify: bool
    discovered_count: int
    fetched_count: int
    candidate_count: int
    qualified_count: int
    rejected_count: int
    promoted_count: int
    robots_blocked_count: int
    ssrf_blocked_count: int
    fetch_error_count: int
    timeout_count: int
    duplicate_count: int
    rejection_summary: dict[str, int] = Field(default_factory=dict)
    error_summary: dict[str, int] = Field(default_factory=dict)
    duration_ms: int
    created_at: str


class DiscoveryRunExecutionResponse(BaseModel):
    run_id: str
    status: str
    adapter_type: str
    query: str
    market: str
    duration_ms: int
    summary: DiscoveryRunSummary
    rejection_summary: dict[str, int] = Field(default_factory=dict)
    candidates_discovered: int = 0
    candidates_saved: int = 0
    candidates_qualified: int = 0
    saved_candidate_ids: list[str] = Field(default_factory=list)
    dry_run: bool = False


class RunCandidatesResponse(BaseModel):
    run_id: str
    candidate_count: int
    qualified_count: int
    rejected_count: int
    promoted_count: int
    candidates: list[DiscoveryCandidateResponse]
    pagination: dict[str, int]


class DiscoveryJobCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    query: str = Field("", max_length=256)
    market: str = "DE"
    adapter_type: str = Field("mock", pattern="^(mock|live_web)$")
    requested_limit: int = Field(10, ge=1, le=100)
    search_depth: int = Field(1, ge=1, le=5)
    fetch_impressum: bool = True
    auto_qualify: bool = True
    schedule: str = Field("daily", pattern="^(daily|weekly|manual)$")
    max_runs: int | None = Field(None, ge=1)
    max_retries: int = Field(3, ge=0, le=10)


class DiscoveryJobUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=128)
    query: str | None = Field(None, max_length=256)
    market: str | None = Field(None, min_length=2, max_length=10)
    adapter_type: str | None = Field(None, pattern="^(mock|live_web)$")
    requested_limit: int | None = Field(None, ge=1, le=100)
    search_depth: int | None = Field(None, ge=1, le=5)
    fetch_impressum: bool | None = None
    auto_qualify: bool | None = None
    schedule: str | None = Field(None, pattern="^(daily|weekly|manual)$")
    max_runs: int | None = Field(None, ge=1)
    max_retries: int | None = Field(None, ge=0, le=10)


class DiscoveryJobResponse(BaseModel):
    id: str
    job_id: str | None = None
    name: str
    query: str
    market: str
    adapter_type: str
    requested_limit: int
    search_depth: int
    fetch_impressum: bool
    auto_qualify: bool
    state: str
    schedule: str
    max_runs: int | None = None
    run_count: int = 0
    last_run_id: str | None = None
    last_run_at: str | None = None
    next_run_at: str | None = None
    locked_by: str | None = None
    lease_until: str | None = None
    consecutive_failures: int = 0
    max_retries: int = 3
    created_at: str
    updated_at: str | None = None


class DiscoveryJobActionRequest(BaseModel):
    actor: str = Field("operator", min_length=1)


class DiscoveryJobClaimRequest(BaseModel):
    worker_id: str = Field(..., min_length=1, max_length=128)
    lease_seconds: int = Field(300, ge=5, le=3600)


class DiscoveryJobClaimResponse(BaseModel):
    job_id: str
    worker_id: str
    lease_until: str
    claimed: bool = True


class DiscoveryJobRecoverResponse(BaseModel):
    recovered_jobs: list[str] = Field(default_factory=list)
    recovered_runs: list[str] = Field(default_factory=list)


class DiscoveryJobExecutionResult(BaseModel):
    job_id: str
    run_id: str | None = None
    status: str
    attempt: int = 1
    duration_ms: int = 0
    candidates_discovered: int = 0
    candidates_saved: int = 0
    candidates_qualified: int = 0
    error_type: str | None = None
    retry_decision: str | None = None
    next_run_at: str | None = None


class DiscoveryJobRunResponse(BaseModel):
    job_id: str
    run_id: str | None = None
    status: str
    attempt: int = 1
    duration_ms: int = 0
    candidates_discovered: int = 0
    candidates_saved: int = 0
    candidates_qualified: int = 0
    error_type: str | None = None
    retry_decision: str | None = None
    next_run_at: str | None = None
    reason: str | None = None


# ============================================================================
# Phase 4.2: Outreach Campaign Management & Draft Review Studio Schemas
# ============================================================================

class OutreachCampaignCreate(BaseModel):
    name: str = Field(..., min_length=1)
    description: str | None = None
    market: str = "DE"
    language: str = "de"
    lead_ids: list[str] = Field(default_factory=list)
    execution_enabled: bool = False
    send_kill_switch: bool = True


class OutreachCampaignUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    market: str | None = None
    language: str | None = None
    execution_enabled: bool | None = None
    send_kill_switch: bool | None = None


class OutreachCampaignStatusRequest(BaseModel):
    status: str = Field(..., min_length=1)
    actor: str = "operator"
    reason: str | None = None


class OutreachCampaignResponse(BaseModel):
    id: str
    name: str
    description: str | None = None
    market: str
    language: str
    status: str
    created_at: str
    updated_at: str
    created_by: str
    approved_at: str | None = None
    approved_by: str | None = None
    execution_enabled: bool
    send_kill_switch: bool


class CampaignRecipientResponse(BaseModel):
    id: str
    campaign_id: str
    lead_id: str
    email: str
    company_name: str
    contact_name: str | None = None
    status: str
    created_at: str
    updated_at: str
    last_error: str | None = None


class EmailDraftResponse(BaseModel):
    id: str
    campaign_id: str
    recipient_id: str
    lead_id: str
    subject: str
    subject_variants: list[str] = Field(default_factory=list)
    selected_subject: str | None = None
    body_text: str
    language: str
    personalization_context: dict[str, Any] = Field(default_factory=dict)
    status: str
    version: int
    created_at: str
    updated_at: str
    approved_at: str | None = None
    approved_by: str | None = None
    approved_version: int | None = None
    approved_version_id: str | None = None
    request_id: str | None = None
    ai_generation_id: str | None = None
    validation_status: str | None = None
    validation_issues: list[str] = Field(default_factory=list)
    rejected_at: str | None = None
    rejected_by: str | None = None
    rejection_reason: str | None = None


class EmailDraftVersionResponse(BaseModel):
    id: str
    draft_id: str
    version: int
    subject: str
    body_text: str
    change_summary: str | None = None
    created_at: str
    created_by: str


class EmailDraftUpdateRequest(BaseModel):
    subject: str | None = None
    selected_subject: str | None = None
    body_text: str | None = None
    change_summary: str | None = None
    actor: str = "operator"


class EmailDraftApproveRequest(BaseModel):
    actor: str = Field(..., min_length=1)


class EmailDraftRejectRequest(BaseModel):
    actor: str = Field(..., min_length=1)
    reason: str = Field(..., min_length=1)


class EmailDraftSimulateResponse(BaseModel):
    simulation: bool = True
    sent: bool = False
    recipient: str
    message_id: str
    draft_id: str
    timestamp: str


class CampaignSummaryResponse(BaseModel):
    campaign_id: str
    total_recipients: int = 0
    queued: int = 0
    drafted: int = 0
    in_review: int = 0
    approved: int = 0
    simulated: int = 0
    rejected: int = 0
    failed: int = 0


class CampaignGenerateDraftsResponse(BaseModel):
    campaign_id: str
    drafts_generated_count: int
    recipients_processed: int


class CampaignSimulateApprovedResponse(BaseModel):
    campaign_id: str
    simulated_count: int
    results: list[dict[str, Any]] = Field(default_factory=list)


# --- Phase 4.3: AI Outreach Intelligence Schemas ---

class AIGenerateRequest(BaseModel):
    preferred_language: str | None = None
    test_hallucination: str | None = None  # Used for deterministic test safety validation


class ValidationResultResponse(BaseModel):
    is_valid: bool
    validation_status: str
    issues: list[str] = Field(default_factory=list)
    confidence_score: float = 1.0


class AIGenerationRecordResponse(BaseModel):
    id: str
    draft_id: str
    campaign_id: str
    recipient_id: str
    lead_id: str
    provider: str
    model: str
    prompt_version: str
    subject_variants: list[str] = Field(default_factory=list)
    body_text: str
    personalization_context: dict[str, Any] = Field(default_factory=dict)
    evidence_references: list[str] = Field(default_factory=list)
    confidence_score: float
    validation_status: str
    validation_issues: list[str] = Field(default_factory=list)
    status: str
    error_message: str | None = None
    generation_attempt_id: str | None = None
    request_id: str | None = None
    retry_count: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    failure_code: str | None = None
    created_at: str
    created_by: str


class CampaignAIGenerateResponse(BaseModel):
    campaign_id: str
    generated_count: int
    recipients_processed: int
    validated_passed_count: int
    validated_issues_count: int
    records: list[AIGenerationRecordResponse] = Field(default_factory=list)


# --- Phase 5.1: External Provider Schemas ---

class ProviderHealthItem(BaseModel):
    provider: str
    category: str
    enabled: bool
    configured: bool
    available: bool
    state: str
    circuit_state: str
    last_error_code: str | None = None
    last_success_at: str | None = None
    failure_count: int = 0
    updated_at: str | None = None


class ProviderHealthResponse(BaseModel):
    providers: list[ProviderHealthItem] = Field(default_factory=list)
    timestamp: str


class ProviderCircuitResetResponse(BaseModel):
    provider: str
    status: str = "success"
    reset: bool = True
    timestamp: str


class ProviderEventItem(BaseModel):
    id: str
    provider: str
    category: str
    operation: str
    request_id: str | None = None
    duration_ms: int = 0
    success: bool
    error_code: str | None = None
    retry_count: int = 0
    fallback_used: bool = False
    created_at: str


class ProviderOpsResponse(BaseModel):
    providers: list[dict[str, Any]] = Field(default_factory=list)
    health: list[ProviderHealthItem] = Field(default_factory=list)
    recent_events: list[ProviderEventItem] = Field(default_factory=list)
    timestamp: str


# --- Phase 5.2: Live Pilot Schemas ---

class AIPilotTestRequest(BaseModel):
    draft_id: str
    preferred_language: str = "de"


class AIPilotTestResponse(BaseModel):
    provider: str
    model: str
    generation_id: str
    draft_version: int
    validation_status: str
    validation_issues: list[str] = Field(default_factory=list)
    duration_ms: int
    request_id: str
    status: str
    timestamp: str


class SearchPilotRequest(BaseModel):
    query: str
    market: str = "DE"
    limit: int = Field(10, ge=1, le=10)


class SearchPilotResponse(BaseModel):
    provider: str
    request_id: str
    duration_ms: int
    result_count: int
    candidate_urls: list[str] = Field(default_factory=list)
    timestamp: str


class DiscoveryPilotRequest(BaseModel):
    query: str
    market: str = "DE"
    limit: int = Field(10, ge=1, le=10)


class DiscoveryPilotResponse(BaseModel):
    run_id: str
    provider: str
    request_id: str
    duration_ms: int
    discovered_count: int
    qualified_count: int
    rejected_count: int
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    timestamp: str


# ============================================================================
# Phase 5.3: Controlled Real Provider Pilot Execution Schemas
# ============================================================================

class RealAIPilotRequest(BaseModel):
    draft_id: str = Field(..., min_length=1)
    preferred_language: str | None = None


class RealAIPilotResponse(BaseModel):
    status: str
    provider: str
    model: str
    draft_id: str
    draft_version: int
    validation_status: str
    validation_issues: list[str] = Field(default_factory=list)
    duration_ms: int
    token_usage: dict[str, Any] = Field(default_factory=dict)
    estimated_cost: float = 0.0
    generation_id: str
    pilot_run_id: str
    audit_id: str
    request_id: str
    timestamp: str


class RealSearchPilotRequest(BaseModel):
    query: str = Field(..., min_length=1)
    market: str = "DE"
    limit: int = Field(10, ge=1, le=10)


class RealSearchPilotResponse(BaseModel):
    status: str
    provider: str
    adapter_type: str = "mock"
    query: str
    market: str
    result_count: int
    accepted_candidates: int
    rejected_candidates: int
    rejection_reasons: list[str] = Field(default_factory=list)
    evidence_count: int
    candidate_ids: list[str] = Field(default_factory=list)
    duration_ms: int
    pilot_run_id: str
    audit_id: str
    request_id: str
    timestamp: str


class ProviderProbeRequest(BaseModel):
    category: str = "ai"


class ProviderProbeResponse(BaseModel):
    provider: str
    category: str
    status: str
    latency_ms: int
    error_code: str | None = None
    timestamp: str


class ProviderPilotRunsResponse(BaseModel):
    runs: list[dict[str, Any]] = Field(default_factory=list)
    count: int


# ============================================================================
# Phase 6.1: Production Outreach Orchestrator & Review Queue Schemas
# ============================================================================

class OrchestrationDryRunRequest(BaseModel):
    campaign_id: str | None = None
    lead_ids: list[str] = Field(default_factory=list)
    generate_mock_drafts: bool = True
    max_items: int = Field(50, ge=1, le=100)


class OrchestrationDryRunResponse(BaseModel):
    status: str
    is_dry_run: bool = True
    metrics: dict[str, Any] = Field(default_factory=dict)
    eligible_leads_count: int
    skipped_leads_count: int
    estimated_cost: float = 0.0
    preview: list[dict[str, Any]] = Field(default_factory=list)
    timestamp: str


class OrchestrationTriggerRequest(BaseModel):
    campaign_id: str | None = None
    lead_ids: list[str] = Field(default_factory=list)
    generate_ai_drafts: bool = True
    max_items: int = Field(50, ge=1, le=100)


class OrchestrationRunResponse(BaseModel):
    id: str
    status: str
    campaign_id: str | None = None
    is_dry_run: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    duration_ms: int = 0
    metrics: dict[str, Any] = Field(default_factory=dict)
    error_summary: str | None = None
    actor: str = "orchestrator"
    request_id: str | None = None
    created_at: str | None = None


class OrchestrationRunsListResponse(BaseModel):
    runs: list[OrchestrationRunResponse] = Field(default_factory=list)
    count: int


class ReviewQueueItemResponse(BaseModel):
    id: str
    draft_id: str
    campaign_id: str
    recipient_id: str
    lead_id: str
    priority_score: int
    priority_band: str
    status: str
    validation_status: str
    validation_issues: list[str] = Field(default_factory=list)
    assigned_to: str | None = None
    decision_by: str | None = None
    decision_at: str | None = None
    decision_reason: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class ReviewQueueListResponse(BaseModel):
    items: list[ReviewQueueItemResponse] = Field(default_factory=list)
    count: int


class ReviewQueueDecisionRequest(BaseModel):
    reason: str | None = None


# ============================================================================
# Phase 6.2: Outreach Execution Governance & Production Safety Schemas
# ============================================================================

class SimulationRequest(BaseModel):
    draft_id: str
    idempotency_key: str | None = None
    actor: str = "operator"


class SimulationResponse(BaseModel):
    intent_id: str
    status: str
    eligibility: bool
    blocking_reasons: list[str]
    estimated_cost: float
    simulation_only: bool = True
    policy_version: str


class ExecutionRequest(BaseModel):
    draft_id: str
    idempotency_key: str | None = None
    actor: str = "operator"


class ExecutionResponse(BaseModel):
    intent_id: str
    status: str
    eligibility: bool
    blocking_reasons: list[str]
    estimated_cost: float
    simulation_only: bool = False
    policy_version: str
    error_code: str | None = None


class ExecutionIntentItemResponse(BaseModel):
    id: str
    campaign_id: str
    recipient_id: str
    draft_id: str
    approval_id: str | None = None
    created_at: str
    status: str
    policy_version: str
    eligibility_snapshot: dict[str, Any] = Field(default_factory=dict)
    simulation_only: bool
    provider: str
    idempotency_key: str | None = None
    executed_at: str | None = None
    error_code: str | None = None


class ExecutionIntentsResponse(BaseModel):
    intents: list[ExecutionIntentItemResponse] = Field(default_factory=list)
    count: int











