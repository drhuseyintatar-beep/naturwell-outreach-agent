export interface DiscoveryRunSummary {
  discovered: number;
  fetched: number;
  candidates: number;
  qualified: number;
  rejected: number;
  promoted: number;
  robots_blocked: number;
  ssrf_blocked: number;
  fetch_errors: number;
  timeouts: number;
  duplicates: number;
  queries_executed?: number;
  search_results_received?: number;
  unique_urls?: number;
}

export interface DiscoveryRun {
  id: string;
  started_at: string;
  finished_at: string | null;
  status: "running" | "completed" | "partial" | "failed";
  adapter_type: string;
  query: string;
  market: string;
  requested_limit: number;
  search_depth: number;
  fetch_impressum: boolean;
  auto_qualify: boolean;
  discovered_count: number;
  fetched_count: number;
  candidate_count: number;
  qualified_count: number;
  rejected_count: number;
  promoted_count: number;
  robots_blocked_count: number;
  ssrf_blocked_count: number;
  fetch_error_count: number;
  timeout_count: number;
  duplicate_count: number;
  rejection_summary: Record<string, number>;
  error_summary: Record<string, number>;
  duration_ms: number;
  created_at: string;
}

export interface EvidenceItem {
  source_url: string;
  excerpt: string;
  field: string;
}

export interface DiscoveryCandidate {
  id: string;
  candidate_id?: string;
  company_name: string;
  website_url: string;
  website?: string;
  website_key: string;
  market: string;
  sector: string;
  contact_email: string | null;
  email?: string | null;
  contact_name: string | null;
  website_languages: string[];
  audience_language: string | null;
  evidence: EvidenceItem[];
  discovery_source: string;
  discovery_run_id?: string | null;
  score: number | null;
  score_rationale: string[];
  status: "pending" | "qualified" | "rejected" | "promoted";
  qualification_status?: string | null;
  qualification_reason: string | null;
  promoted_lead_id: string | null;
  discovered_at: string;
  created_at: string;
}

export interface AuditLogItem {
  id: string;
  action: string;
  entity_type: string;
  entity_id: string;
  actor: string;
  details: Record<string, unknown>;
  created_at: string;
}

export interface CandidateWorkspaceSummary {
  total: number;
  pending: number;
  qualified: number;
  rejected: number;
  promoted: number;
  ready_for_review: number;
  has_contact_email_count: number;
  has_evidence_count: number;
  score_distribution: Record<string, number>;
  queue_distribution: Record<string, number>;
}

export interface NewRunPayload {
  adapter_type: "mock" | "live";
  search_provider?: string;
  query: string;
  market: string;
  limit: number;
  search_depth: number;
  fetch_impressum: boolean;
  auto_qualify: boolean;
  dry_run: boolean;
}

/**
 * Standardize HTTP error messages to prevent leaking tracebacks or secrets to the UI.
 */
export function formatHttpError(status: number, detail?: string): string {
  if (detail && typeof detail === "string") {
    // Sanitize any potential secret or file path keywords
    const lower = detail.toLowerCase();
    if (
      lower.includes("secret") ||
      lower.includes("key") ||
      lower.includes("password") ||
      lower.includes("token") ||
      lower.includes("traceback") ||
      lower.includes("file \"")
    ) {
      return "An unexpected server error occurred. Please consult the audit log.";
    }
  }

  switch (status) {
    case 400:
      return detail || "Invalid request. Please check input parameters.";
    case 401:
    case 403:
      return detail || "Forbidden: Insufficient role permissions.";
    case 404:
      return detail || "The requested resource was not found.";
    case 409:
      return detail || "Operation could not be completed because the resource state changed.";
    case 422:
      return "Some input values are invalid. Please check the form.";
    case 429:
      return "Rate limit exceeded. Please try again shortly.";
    case 500:
    default:
      return "Server error. Please check the audit log or server logs.";
  }
}

/**
 * Separate search result snippet context from verified website evidence.
 */
export function separateEvidenceAndContext(
  evidence: EvidenceItem[],
  discoverySource: string
): { verifiedEvidence: EvidenceItem[]; searchContext: string | null } {
  const verifiedEvidence: EvidenceItem[] = [];
  let searchContext: string | null = null;

  if (discoverySource && discoverySource.startsWith("live_web:")) {
    searchContext = discoverySource.replace("live_web:", "");
  }

  for (const item of evidence) {
    // Strictly verify evidence is tied to a valid source URL and has excerpt
    if (item.source_url && item.excerpt) {
      verifiedEvidence.push(item);
    }
  }

  return { verifiedEvidence, searchContext };
}

/**
 * Check if a candidate is eligible for manual promotion.
 */
export function isPromotable(candidate: DiscoveryCandidate): boolean {
  return candidate.status === "qualified" && !candidate.promoted_lead_id;
}

/**
 * Determine if live discovery warnings should be displayed.
 */
export function shouldShowLiveWarning(adapterType: string): boolean {
  return adapterType === "live";
}

// ============================================================================
// Phase 4.2: Outreach Campaign Management & Draft Review Studio Interfaces
// ============================================================================

export type CampaignStatus =
  | "draft"
  | "review"
  | "approved"
  | "running"
  | "paused"
  | "completed"
  | "cancelled";

export type RecipientStatus =
  | "queued"
  | "drafted"
  | "review"
  | "approved"
  | "sent_simulated"
  | "rejected"
  | "skipped"
  | "failed";

export type DraftStatus =
  | "generated"
  | "edited"
  | "review"
  | "approved"
  | "rejected"
  | "simulated";

export interface OutreachCampaign {
  id: string;
  name: string;
  description: string | null;
  market: string;
  language: string;
  status: CampaignStatus;
  created_at: string;
  updated_at: string;
  created_by: string;
  approved_at: string | null;
  approved_by: string | null;
}

export interface CampaignRecipient {
  id: string;
  campaign_id: string;
  lead_id: string;
  email: string;
  company_name: string;
  contact_name: string | null;
  status: RecipientStatus;
  created_at: string;
  updated_at: string;
  last_error: string | null;
}

export interface EmailDraft {
  id: string;
  campaign_id: string;
  recipient_id: string;
  lead_id: string;
  subject: string;
  subject_variants: string[];
  selected_subject: string | null;
  body_text: string;
  language: string;
  personalization_context: {
    source?: string;
    facts?: string[];
    VERIFIED_FACTS?: string[];
    SEARCH_CONTEXT?: string;
    QUALIFICATION_RATIONALE?: string[];
    GENERATED_INFERENCE?: string;
    sector?: string;
    market?: string;
    [key: string]: unknown;
  };
  status: DraftStatus;
  version: number;
  ai_generation_id?: string | null;
  validation_status?: "passed" | "failed" | "needs_review";
  validation_issues?: string[];
  created_at: string;
  updated_at: string;
  approved_at: string | null;
  approved_by: string | null;
  rejected_at: string | null;
  rejected_by: string | null;
  rejection_reason: string | null;
}

export interface EmailDraftVersion {
  id: string;
  draft_id: string;
  version: number;
  subject: string;
  body_text: string;
  change_summary: string | null;
  created_at: string;
  created_by: string;
}

export interface AIGenerationRecord {
  id: string;
  draft_id: string;
  campaign_id: string;
  recipient_id: string;
  lead_id: string;
  provider: string;
  model: string;
  prompt_version: string;
  subject_variants: string[];
  body_text: string;
  personalization_context: Record<string, unknown>;
  evidence_references: string[];
  confidence_score: number;
  validation_status: "passed" | "failed" | "needs_review";
  validation_issues: string[];
  status: "success" | "failed" | "needs_review";
  error_message: string | null;
  created_at: string;
  created_by: string;
}

export interface ValidationResult {
  is_valid: boolean;
  validation_status: "passed" | "failed" | "needs_review";
  issues: string[];
  confidence_score: number;
}

export interface CampaignSummary {
  campaign_id: string;
  total_recipients: number;
  queued: number;
  drafted: number;
  in_review: number;
  approved: number;
  simulated: number;
  rejected: number;
  failed: number;
}

export interface SimulatedSendResult {
  simulation: boolean;
  sent: boolean;
  recipient: string;
  message_id: string;
  draft_id: string;
  timestamp: string;
}

/**
 * Validates if an email draft is eligible for human approval.
 * Enforces that failing validation drafts cannot be approved without correction.
 */
export function canApproveDraft(draft: EmailDraft): boolean {
  if (!draft) return false;
  if (!draft.subject || !draft.subject.trim()) return false;
  if (!draft.body_text || !draft.body_text.trim()) return false;
  if (draft.validation_status === "failed") return false;
  return draft.status === "generated" || draft.status === "edited" || draft.status === "review";
}

/**
 * Validates if an email draft is eligible for test-mode simulation.
 */
export function canSimulateSend(draft: EmailDraft): boolean {
  if (!draft) return false;
  return draft.status === "approved";
}

// ============================================================================
// Phase 5.0: Production Hardening, Observability & Operational Control Plane
// ============================================================================

export interface HealthResponse {
  status: string;
  service: string;
  version: string;
  test_mode: boolean;
  require_human_approval: boolean;
  database: string;
}

export interface LivenessResponse {
  status: string;
  service: string;
  version: string;
  uptime_seconds: number;
}

export interface ReadinessResponse {
  status: string;
  service: string;
  version: string;
  database: string;
  reason: string;
}

export interface ConfigResponse {
  service: string;
  version: string;
  test_mode: boolean;
  require_human_approval: boolean;
  database_path: string;
  hostinger_email: string;
  smtp_host: string;
  smtp_port: number;
  email_from_name: string;
  test_recipient_configured: boolean;
  rate_limit_api_per_minute: number;
  rate_limit_discovery_per_hour: number;
  rate_limit_ai_per_minute: number;
  rate_limit_simulation_per_minute: number;
  rate_limit_campaign_batch: number;
}

export interface MetricsSummaryResponse {
  discovery: {
    total_runs: number;
    runs_by_status: Record<string, number>;
    total_candidates: number;
    candidates_by_status: Record<string, number>;
    jobs_by_state: Record<string, number>;
  };
  outreach: {
    total_leads: number;
    total_campaigns: number;
    campaigns_by_status: Record<string, number>;
    total_drafts: number;
    drafts_by_status: Record<string, number>;
    simulations_sent: number;
    blocked_sends: number;
    total_suppressions: number;
  };
  ai_intelligence: {
    total_generations: number;
    generations_by_status: Record<string, number>;
    validation_passed: number;
    validation_failed: number;
  };
  observability: {
    total_audit_events: number;
  };
}

export interface DbCheckResponse {
  status: "ok" | "degraded";
  integrity_check: string[];
  foreign_key_violations: unknown[];
  table_count: number;
  tables: string[];
}

export interface BackupResponse {
  status: string;
  backup_path: string;
  message?: string;
}

export interface JobRecoveryResponse {
  recovered_jobs: string[];
  recovered_runs: string[];
}

export interface PaginatedAuditLogResponse {
  items: AuditLogItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface AuditLogFilterOptions {
  limit?: number;
  offset?: number;
  action?: string;
  entity_type?: string;
  actor?: string;
  start_date?: string;
  end_date?: string;
}

export async function getHealth(baseUrl: string = ""): Promise<HealthResponse> {
  const res = await fetch(`${baseUrl}/health`);
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function getHealthLiveness(baseUrl: string = ""): Promise<LivenessResponse> {
  const res = await fetch(`${baseUrl}/health/liveness`);
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function getHealthReadiness(baseUrl: string = ""): Promise<ReadinessResponse> {
  const res = await fetch(`${baseUrl}/health/readiness`);
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function getHealthConfig(baseUrl: string = ""): Promise<ConfigResponse> {
  const res = await fetch(`${baseUrl}/health/config`);
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function getMetricsSummary(baseUrl: string = ""): Promise<MetricsSummaryResponse> {
  const res = await fetch(`${baseUrl}/metrics/summary`);
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function checkDbIntegrity(baseUrl: string = ""): Promise<DbCheckResponse> {
  const res = await fetch(`${baseUrl}/ops/db-check`);
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function createBackup(backupPath?: string, baseUrl: string = ""): Promise<BackupResponse> {
  const url = backupPath ? `${baseUrl}/ops/backup?backup_path=${encodeURIComponent(backupPath)}` : `${baseUrl}/ops/backup`;
  const res = await fetch(url, { method: "POST" });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function recoverJobs(baseUrl: string = ""): Promise<JobRecoveryResponse> {
  const res = await fetch(`${baseUrl}/ops/recover-jobs`, { method: "POST" });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function listAuditLogsPaginated(
  options: AuditLogFilterOptions = {},
  baseUrl: string = ""
): Promise<PaginatedAuditLogResponse> {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.append("limit", options.limit.toString());
  if (options.offset !== undefined) params.append("offset", options.offset.toString());
  if (options.action) params.append("action", options.action);
  if (options.entity_type) params.append("entity_type", options.entity_type);
  if (options.actor) params.append("actor", options.actor);
  if (options.start_date) params.append("start_date", options.start_date);
  if (options.end_date) params.append("end_date", options.end_date);

  const res = await fetch(`${baseUrl}/ops/audit-log?${params.toString()}`);
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

// Phase 5.1: External Provider Integration & Circuit Interfaces
// ============================================================================

export interface ProviderHealthItem {
  provider: string;
  category: "ai" | "search";
  enabled: boolean;
  configured: boolean;
  available: boolean;
  state: "healthy" | "degraded" | "failed" | "disabled" | "circuit_open";
  circuit_state: "CLOSED" | "OPEN" | "HALF_OPEN";
  last_error_code: string | null;
  last_success_at: string | null;
  failure_count: number;
  updated_at: string | null;
}

export interface ProviderHealthResponse {
  providers: ProviderHealthItem[];
  timestamp: string;
}

export interface ProviderCircuitResetResponse {
  provider: string;
  status: string;
  reset: boolean;
  timestamp: string;
}

export interface ProviderEventItem {
  id: string;
  provider: string;
  category: string;
  operation: string;
  request_id: string | null;
  duration_ms: number;
  success: boolean;
  error_code: string | null;
  retry_count: number;
  fallback_used: boolean;
  created_at: string;
}

export interface ProviderOpsResponse {
  providers: Array<{
    name: string;
    category: string;
    enabled: boolean;
    circuit: Record<string, any>;
  }>;
  health: ProviderHealthItem[];
  recent_events: ProviderEventItem[];
  timestamp: string;
}

export async function getProviderHealth(baseUrl: string = ""): Promise<ProviderHealthResponse> {
  const res = await fetch(`${baseUrl}/health/providers`);
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function getProviderOps(baseUrl: string = ""): Promise<ProviderOpsResponse> {
  const res = await fetch(`${baseUrl}/ops/providers`);
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function resetProviderCircuit(
  provider: string,
  category: "ai" | "search" = "ai",
  baseUrl: string = ""
): Promise<ProviderCircuitResetResponse> {
  const res = await fetch(`${baseUrl}/ops/providers/${encodeURIComponent(provider)}/reset-circuit?category=${encodeURIComponent(category)}`, {
    method: "POST",
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

// --- Phase 5.2 Pilot Interfaces and API Client Calls ---

export interface AIPilotTestRequest {
  draft_id: string;
  preferred_language?: string;
}

export interface AIPilotTestResponse {
  provider: string;
  model: string;
  generation_id: string;
  draft_version: number;
  validation_status: string;
  validation_issues: string[];
  duration_ms: number;
  request_id: string;
  status: string;
  timestamp: string;
}

export interface SearchPilotRequest {
  query: string;
  market?: string;
  limit?: number;
}

export interface SearchPilotResponse {
  provider: string;
  request_id: string;
  duration_ms: number;
  result_count: number;
  candidate_urls: string[];
  timestamp: string;
}

export interface DiscoveryPilotRequest {
  query: string;
  market?: string;
  limit?: number;
}

export interface DiscoveryPilotResponse {
  run_id: string;
  provider: string;
  request_id: string;
  duration_ms: number;
  discovered_count: number;
  qualified_count: number;
  rejected_count: number;
  candidates: Array<{
    id: string;
    company_name: string;
    website_url: string;
    market: string;
    score: number | null;
    status: string;
    qualification_reason: string | null;
  }>;
  timestamp: string;
}

export async function runAIPilot(payload: AIPilotTestRequest, baseUrl: string = ""): Promise<AIPilotTestResponse> {
  const res = await fetch(`${baseUrl}/ops/ai/pilot/test`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function runSearchPilot(payload: SearchPilotRequest, baseUrl: string = ""): Promise<SearchPilotResponse> {
  const res = await fetch(`${baseUrl}/ops/search/pilot`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function runDiscoveryPilot(payload: DiscoveryPilotRequest, baseUrl: string = ""): Promise<DiscoveryPilotResponse> {
  const res = await fetch(`${baseUrl}/ops/discovery/pilot`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export interface RealAIPilotRequest {
  draft_id: string;
  preferred_language?: string;
}

export interface RealAIPilotResponse {
  status: string;
  provider: string;
  model: string;
  draft_id: string;
  draft_version: number;
  validation_status: string;
  validation_issues: string[];
  duration_ms: number;
  token_usage: Record<string, any>;
  estimated_cost: number;
  generation_id: string;
  pilot_run_id: string;
  audit_id: string;
  request_id: string;
  timestamp: string;
}

export interface RealSearchPilotRequest {
  query: string;
  market?: string;
  limit?: number;
}

export interface RealSearchPilotResponse {
  status: string;
  provider: string;
  query: string;
  market: string;
  result_count: number;
  accepted_candidates: number;
  rejected_candidates: number;
  rejection_reasons: string[];
  evidence_count: number;
  candidate_ids: string[];
  duration_ms: number;
  pilot_run_id: string;
  audit_id: string;
  request_id: string;
  timestamp: string;
}

export interface ProviderProbeRequest {
  category: "ai" | "search";
}

export interface ProviderProbeResponse {
  provider: string;
  category: string;
  status: string;
  latency_ms: number;
  error_code: string | null;
  timestamp: string;
}

export interface ProviderPilotRunsResponse {
  runs: Array<Record<string, any>>;
  count: number;
}

export async function runRealAIPilot(payload: RealAIPilotRequest, baseUrl: string = ""): Promise<RealAIPilotResponse> {
  const res = await fetch(`${baseUrl}/ops/ai/pilot/real`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function runRealSearchPilot(payload: RealSearchPilotRequest, baseUrl: string = ""): Promise<RealSearchPilotResponse> {
  const res = await fetch(`${baseUrl}/ops/search/pilot/real`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function probeProvider(provider: string, payload: ProviderProbeRequest, baseUrl: string = ""): Promise<ProviderProbeResponse> {
  const res = await fetch(`${baseUrl}/ops/providers/${encodeURIComponent(provider)}/probe`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function listPilotRuns(limit: number = 50, baseUrl: string = ""): Promise<ProviderPilotRunsResponse> {
  const res = await fetch(`${baseUrl}/ops/pilot/runs?limit=${limit}`, {
    method: "GET",
    headers: { "Content-Type": "application/json" },
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

// ============================================================================
// Phase 6.1: Production Outreach Orchestrator & Review Queue Client
// ============================================================================

export interface OrchestrationDryRunRequest {
  campaign_id?: string;
  lead_ids?: string[];
  generate_mock_drafts?: boolean;
  max_items?: number;
}

export interface OrchestrationDryRunResponse {
  status: string;
  is_dry_run: boolean;
  metrics: Record<string, any>;
  eligible_leads_count: number;
  skipped_leads_count: number;
  estimated_cost: number;
  preview: Array<Record<string, any>>;
  timestamp: string;
}

export interface OrchestrationTriggerRequest {
  campaign_id?: string;
  lead_ids?: string[];
  generate_ai_drafts?: boolean;
  max_items?: number;
}

export interface OrchestrationRunResponse {
  id: string;
  status: string;
  campaign_id: string | null;
  is_dry_run: boolean;
  started_at: string | null;
  finished_at: string | null;
  duration_ms: number;
  metrics: Record<string, any>;
  error_summary: string | null;
  actor: string;
  request_id: string | null;
  created_at: string | null;
}

export interface OrchestrationRunsListResponse {
  runs: OrchestrationRunResponse[];
  count: number;
}

export interface ReviewQueueItemResponse {
  id: string;
  draft_id: string;
  campaign_id: string;
  recipient_id: string;
  lead_id: string;
  priority_score: number;
  priority_band: string;
  status: string;
  validation_status: string;
  validation_issues: string[];
  assigned_to: string | null;
  decision_by: string | null;
  decision_at: string | null;
  decision_reason: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface ReviewQueueListResponse {
  items: ReviewQueueItemResponse[];
  count: number;
}

export interface ReviewQueueDecisionRequest {
  reason?: string;
}

export async function orchestrateDryRun(
  payload: OrchestrationDryRunRequest,
  baseUrl: string = ""
): Promise<OrchestrationDryRunResponse> {
  const res = await fetch(`${baseUrl}/outreach/orchestrate/dry-run`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Actor-Role": "admin",
      "X-Actor-Id": "operator",
    },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function triggerOrchestration(
  payload: OrchestrationTriggerRequest,
  baseUrl: string = ""
): Promise<OrchestrationRunResponse> {
  const res = await fetch(`${baseUrl}/outreach/orchestrate`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Actor-Role": "admin",
      "X-Actor-Id": "operator",
    },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function listOrchestrationRuns(
  limit: number = 50,
  offset: number = 0,
  baseUrl: string = ""
): Promise<OrchestrationRunsListResponse> {
  const res = await fetch(`${baseUrl}/outreach/orchestrate/runs?limit=${limit}&offset=${offset}`, {
    method: "GET",
    headers: {
      "Content-Type": "application/json",
      "X-Actor-Role": "admin",
      "X-Actor-Id": "operator",
    },
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

export async function getOrchestrationRun(
  runId: string,
  baseUrl: string = ""
): Promise<OrchestrationRunResponse> {
  const res = await fetch(`${baseUrl}/outreach/orchestrate/runs/${encodeURIComponent(runId)}`, {
    method: "GET",
    headers: {
      "Content-Type": "application/json",
      "X-Actor-Role": "admin",
      "X-Actor-Id": "operator",
    },
  });
  if (!res.ok) throw new Error(formatHttpError(res.status));
  return res.json();
}

async function extractErrorDetail(res: Response): Promise<string | undefined> {
  try {
    const body = await res.json();
    if (body && typeof body.detail === "string") return body.detail;
    if (body?.error && typeof body.error.message === "string") return body.error.message;
  } catch {
    // ignore non-JSON error body
  }
  return undefined;
}

export async function listReviewQueue(
  status?: string,
  campaignId?: string,
  limit: number = 50,
  offset: number = 0,
  baseUrl: string = ""
): Promise<ReviewQueueListResponse> {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (status) params.set("status", status);
  if (campaignId) params.set("campaign_id", campaignId);

  const res = await fetch(`${baseUrl}/outreach/review-queue?${params.toString()}`, {
    method: "GET",
    headers: {
      "Content-Type": "application/json",
    },
  });
  if (!res.ok) throw new Error(formatHttpError(res.status, await extractErrorDetail(res)));
  return res.json();
}

export async function getReviewQueueItem(
  itemId: string,
  baseUrl: string = ""
): Promise<ReviewQueueItemResponse> {
  const res = await fetch(`${baseUrl}/outreach/review-queue/${encodeURIComponent(itemId)}`, {
    method: "GET",
    headers: {
      "Content-Type": "application/json",
    },
  });
  if (!res.ok) throw new Error(formatHttpError(res.status, await extractErrorDetail(res)));
  return res.json();
}

export async function approveReviewQueueItem(
  itemId: string,
  payload: ReviewQueueDecisionRequest = {},
  baseUrl: string = ""
): Promise<ReviewQueueItemResponse> {
  const res = await fetch(`${baseUrl}/outreach/review-queue/${encodeURIComponent(itemId)}/approve`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Actor-Role": "reviewer",
      "X-Actor-Name": "reviewer-1",
    },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(formatHttpError(res.status, await extractErrorDetail(res)));
  return res.json();
}

export async function rejectReviewQueueItem(
  itemId: string,
  payload: ReviewQueueDecisionRequest = {},
  baseUrl: string = ""
): Promise<ReviewQueueItemResponse> {
  const res = await fetch(`${baseUrl}/outreach/review-queue/${encodeURIComponent(itemId)}/reject`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Actor-Role": "reviewer",
      "X-Actor-Name": "reviewer-1",
    },
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(formatHttpError(res.status, await extractErrorDetail(res)));
  return res.json();
}







