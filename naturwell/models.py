from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Language = Literal["de", "en", "tr"]


@dataclass(frozen=True)
class Evidence:
    source_url: str
    excerpt: str
    field: Literal["company", "service", "audience", "language", "contact"]


@dataclass(frozen=True)
class LeadInput:
    company_name: str
    website_url: str
    market: str
    sector: str
    contact_email: str | None = None
    contact_name: str | None = None
    website_languages: list[str] = field(default_factory=list)
    audience_language: str | None = None
    evidence: list[Evidence] = field(default_factory=list)


@dataclass(frozen=True)
class ScoreResult:
    score: int
    rationale: list[str]


@dataclass(frozen=True)
class Draft:
    id: str
    lead_id: str
    campaign_id: str
    language: str
    subjects: list[str]
    body: str
    evidence: list[Evidence]
    status: str
    selected_subject: str | None = None
    approved_by: str | None = None
    approved_at: str | None = None
    rejection_reason: str | None = None


@dataclass(frozen=True)
class DiscoveryCandidate:
    id: str
    company_name: str
    website_url: str
    market: str
    sector: str
    contact_email: str | None = None
    contact_name: str | None = None
    website_languages: list[str] = field(default_factory=list)
    audience_language: str | None = None
    evidence: list[Evidence] = field(default_factory=list)
    discovery_source: str = "directory"
    discovery_run_id: str | None = None
    score: int | None = None
    score_rationale: list[str] = field(default_factory=list)
    status: Literal["pending", "qualified", "potential_partner", "rejected", "promoted"] = "pending"
    qualification_reason: str | None = None
    promoted_lead_id: str | None = None
    discovered_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True)
class DiscoveryRun:
    id: str
    started_at: str
    finished_at: str | None = None
    status: Literal["running", "completed", "partial", "failed"] = "running"
    adapter_type: str = "mock"
    query: str = ""
    market: str = "DE"
    requested_limit: int = 10
    search_depth: int = 1
    fetch_impressum: bool = True
    auto_qualify: bool = True
    discovered_count: int = 0
    fetched_count: int = 0
    candidate_count: int = 0
    qualified_count: int = 0
    rejected_count: int = 0
    promoted_count: int = 0
    robots_blocked_count: int = 0
    ssrf_blocked_count: int = 0
    fetch_error_count: int = 0
    timeout_count: int = 0
    duplicate_count: int = 0
    rejection_summary: dict[str, int] = field(default_factory=dict)
    error_summary: dict[str, int] = field(default_factory=dict)
    duration_ms: int = 0
    created_at: str | None = None
    job_id: str | None = None


@dataclass(frozen=True)
class DiscoveryJob:
    id: str
    name: str
    query: str = ""
    market: str = "DE"
    adapter_type: str = "mock"
    requested_limit: int = 10
    search_depth: int = 1
    fetch_impressum: bool = True
    auto_qualify: bool = True
    state: Literal["active", "paused", "disabled"] = "active"
    schedule: Literal["daily", "weekly", "manual"] = "daily"
    max_runs: int | None = None
    run_count: int = 0
    last_run_id: str | None = None
    last_run_at: str | None = None
    next_run_at: str | None = None
    locked_by: str | None = None
    lease_until: str | None = None
    consecutive_failures: int = 0
    max_retries: int = 3
    created_at: str | None = None
    updated_at: str | None = None


CampaignStatus = Literal["draft", "review", "approved", "running", "paused", "completed", "cancelled"]
RecipientStatus = Literal["queued", "drafted", "review", "approved", "sent_simulated", "rejected", "skipped", "failed"]
DraftStatus = Literal["generated", "edited", "review", "approved", "rejected", "simulated"]


@dataclass(frozen=True)
class OutreachCampaign:
    id: str
    name: str
    description: str | None = None
    market: str = "DE"
    language: str = "de"
    status: CampaignStatus = "draft"
    created_at: str | None = None
    updated_at: str | None = None
    created_by: str = "operator"
    approved_at: str | None = None
    approved_by: str | None = None
    execution_enabled: bool = False
    send_kill_switch: bool = True


@dataclass(frozen=True)
class CampaignRecipient:
    id: str
    campaign_id: str
    lead_id: str
    email: str
    company_name: str
    contact_name: str | None = None
    status: RecipientStatus = "queued"
    created_at: str | None = None
    updated_at: str | None = None
    last_error: str | None = None


@dataclass(frozen=True)
class EmailDraft:
    id: str
    campaign_id: str
    recipient_id: str
    lead_id: str
    subject: str
    subject_variants: list[str] = field(default_factory=list)
    selected_subject: str | None = None
    body_text: str = ""
    language: str = "de"
    personalization_context: dict[str, Any] = field(default_factory=dict)
    status: DraftStatus = "generated"
    version: int = 1
    created_at: str | None = None
    updated_at: str | None = None
    approved_at: str | None = None
    approved_by: str | None = None
    approved_version: int | None = None
    approved_version_id: str | None = None
    request_id: str | None = None
    rejected_at: str | None = None
    rejected_by: str | None = None
    rejection_reason: str | None = None
    # Fail-closed: a draft is unvalidated until the hallucination guard has run.
    validation_status: str = "pending"
    validation_issues: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class EmailDraftVersion:
    id: str
    draft_id: str
    version: int
    subject: str
    body_text: str
    change_summary: str | None = None
    created_at: str | None = None
    created_by: str = "operator"


AIGenerationStatus = Literal["success", "failed", "needs_review"]
AIValidationStatus = Literal["passed", "failed", "needs_review"]


@dataclass(frozen=True)
class ValidationResult:
    is_valid: bool
    validation_status: AIValidationStatus
    issues: list[str] = field(default_factory=list)
    confidence_score: float = 1.0


@dataclass(frozen=True)
class AIGenerationRecord:
    id: str
    draft_id: str
    campaign_id: str
    recipient_id: str
    lead_id: str
    provider: str = "mock"
    model: str = "naturwell-outreach-v1"
    prompt_version: str = "v1"
    subject_variants: list[str] = field(default_factory=list)
    body_text: str = ""
    personalization_context: dict[str, Any] = field(default_factory=dict)
    evidence_references: list[str] = field(default_factory=list)
    confidence_score: float = 1.0
    validation_status: AIValidationStatus = "passed"
    validation_issues: list[str] = field(default_factory=list)
    status: AIGenerationStatus = "success"
    error_message: str | None = None
    generation_attempt_id: str | None = None
    request_id: str | None = None
    retry_count: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    failure_code: str | None = None
    created_at: str | None = None
    created_by: str = "ai_engine"


@dataclass(frozen=True)
class ProviderPilotRun:
    id: str
    provider_type: str
    provider_name: str
    operation: str
    status: str
    started_at: str
    finished_at: str | None = None
    latency_ms: int = 0
    request_count: int = 1
    result_count: int = 0
    token_usage: dict[str, Any] = field(default_factory=dict)
    estimated_cost: float = 0.0
    validation_status: str | None = None
    error_code: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    created_at: str | None = None


OrchestrationRunStatus = Literal["pending", "running", "completed", "partial", "failed", "cancelled"]
ReviewQueueStatus = Literal["pending_review", "approved", "rejected", "validation_failed", "expired"]


@dataclass(frozen=True)
class OutreachOrchestrationRun:
    id: str
    status: OrchestrationRunStatus
    campaign_id: str | None = None
    is_dry_run: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    duration_ms: int = 0
    metrics: dict[str, Any] = field(default_factory=dict)
    error_summary: str | None = None
    actor: str = "orchestrator"
    request_id: str | None = None
    created_at: str | None = None


@dataclass(frozen=True)
class OutreachReviewQueueItem:
    id: str
    draft_id: str
    campaign_id: str
    recipient_id: str
    lead_id: str
    priority_score: int = 0
    priority_band: str = "C"
    status: ReviewQueueStatus = "pending_review"
    validation_status: str = "passed"
    validation_issues: list[str] = field(default_factory=list)
    assigned_to: str | None = None
    decision_by: str | None = None
    decision_at: str | None = None
    decision_reason: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


ExecutionIntentStatus = Literal["created", "eligible", "sending", "blocked", "simulated", "executed", "failed", "cancelled"]


@dataclass(frozen=True)
class ExecutionIntent:
    id: str
    campaign_id: str
    recipient_id: str
    draft_id: str
    approval_id: str | None
    created_at: str
    status: ExecutionIntentStatus
    policy_version: str
    eligibility_snapshot: dict[str, Any] = field(default_factory=dict)
    simulation_only: bool = True
    provider: str = "mock"
    idempotency_key: str | None = None
    executed_at: str | None = None
    error_code: str | None = None
    requested_by: str = "system"


