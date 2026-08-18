import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  formatHttpError,
  canApproveDraft,
  canSimulateSend,
  getHealth,
  getHealthLiveness,
  getHealthReadiness,
  getHealthConfig,
  getMetricsSummary,
  checkDbIntegrity,
  createBackup,
  recoverJobs,
  listAuditLogsPaginated,
  EmailDraft,
} from "../src/control-center/api-client.js";

describe("Phase 5.0 Production Hardening & Control Plane API Client Tests", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("formats HTTP errors securely without secret leaks", () => {
    expect(formatHttpError(400, "INVALID_STATE")).toBe("INVALID_STATE");
    expect(formatHttpError(404)).toBe("The requested resource was not found.");
    expect(formatHttpError(429)).toBe("Rate limit exceeded. Please try again shortly.");
    expect(formatHttpError(500, "Traceback (most recent call last): /secret/key")).toBe(
      "An unexpected server error occurred. Please consult the audit log."
    );
  });

  it("checks human approval and simulation eligibility", () => {
    const draft: EmailDraft = {
      id: "d-1",
      campaign_id: "c-1",
      recipient_id: "r-1",
      lead_id: "l-1",
      language: "de",
      subject: "Partnership Inquiry",
      subject_variants: ["Partnership Inquiry"],
      selected_subject: "Partnership Inquiry",
      body_text: "Hello, we would like to collaborate.",
      personalization_context: { facts: ["Verified Clinic"] },
      version: 1,
      status: "generated",
      validation_status: "passed",
      validation_issues: [],
      approved_at: null,
      approved_by: null,
      rejected_at: null,
      rejected_by: null,
      rejection_reason: null,
      created_at: "2026-08-15T00:00:00Z",
      updated_at: "2026-08-15T00:00:00Z",
    };

    expect(canApproveDraft(draft)).toBe(true);

    const failingDraft: EmailDraft = { ...draft, validation_status: "failed" };
    expect(canApproveDraft(failingDraft)).toBe(false);

    expect(canSimulateSend(draft)).toBe(false);
    const approvedDraft: EmailDraft = { ...draft, status: "approved" };
    expect(canSimulateSend(approvedDraft)).toBe(true);
  });

  it("fetches health endpoints", async () => {
    const mockHealth = {
      status: "ok",
      service: "naturwell-outreach-agent",
      version: "2.0.0",
      test_mode: true,
      require_human_approval: true,
      database: "connected",
    };
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockHealth,
    });

    const res = await getHealth();
    expect(res.service).toBe("naturwell-outreach-agent");
    expect(res.test_mode).toBe(true);
  });

  it("fetches liveness and readiness probes", async () => {
    const mockLiveness = {
      status: "alive",
      service: "naturwell-outreach-agent",
      version: "2.0.0",
      uptime_seconds: 120,
    };
    const mockReadiness = {
      status: "ready",
      service: "naturwell-outreach-agent",
      version: "2.0.0",
      database: "connected",
      reason: "READY",
    };

    global.fetch = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => mockLiveness,
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => mockReadiness,
      });

    const liveness = await getHealthLiveness();
    expect(liveness.status).toBe("alive");

    const readiness = await getHealthReadiness();
    expect(readiness.status).toBe("ready");
    expect(readiness.database).toBe("connected");
  });

  it("fetches safe config introspection without secret leakage", async () => {
    const mockConfig = {
      service: "naturwell-outreach-agent",
      version: "2.0.0",
      test_mode: true,
      require_human_approval: true,
      database_path: "data/naturwell.db",
      hostinger_email: "info@naturwell.com.tr",
      smtp_host: "smtp.hostinger.com",
      smtp_port: 465,
      email_from_name: "Naturwell Healthcare",
      test_recipient_configured: false,
      rate_limit_api_per_minute: 60,
      rate_limit_discovery_per_hour: 10,
      rate_limit_ai_per_minute: 5,
      rate_limit_simulation_per_minute: 30,
      rate_limit_campaign_batch: 50,
    };

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockConfig,
    });

    const cfg = await getHealthConfig();
    expect(cfg.hostinger_email).toBe("info@naturwell.com.tr");
    expect((cfg as any).hostinger_email_password).toBeUndefined();
    expect((cfg as any).ai_api_key).toBeUndefined();
  });

  it("fetches metrics summary and performs ops diagnostics", async () => {
    const mockMetrics = {
      discovery: { total_runs: 5, runs_by_status: { completed: 5 }, total_candidates: 10, candidates_by_status: {}, jobs_by_state: {} },
      outreach: { total_leads: 8, total_campaigns: 2, campaigns_by_status: {}, total_drafts: 4, drafts_by_status: {}, simulations_sent: 2, blocked_sends: 0, total_suppressions: 1 },
      ai_intelligence: { total_generations: 3, generations_by_status: {}, validation_passed: 3, validation_failed: 0 },
      observability: { total_audit_events: 25 },
    };

    global.fetch = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => mockMetrics,
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ status: "ok", integrity_check: ["ok"], foreign_key_violations: [], table_count: 15, tables: [] }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ status: "success", backup_path: "data/backup.db" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ recovered_jobs: ["j-1"], recovered_runs: ["r-1"] }),
      });

    const metrics = await getMetricsSummary();
    expect(metrics.outreach.total_leads).toBe(8);

    const dbCheck = await checkDbIntegrity();
    expect(dbCheck.status).toBe("ok");

    const backup = await createBackup();
    expect(backup.status).toBe("success");

    const recovery = await recoverJobs();
    expect(recovery.recovered_jobs).toHaveLength(1);
  });

  it("lists paginated audit logs with multi-field filtering", async () => {
    const mockAudit = {
      items: [
        {
          id: "aud-1",
          action: "campaign_created",
          entity_type: "outreach_campaign",
          entity_id: "c-100",
          actor: "reviewer_1",
          details: {},
          created_at: "2026-08-15T00:00:00Z",
        },
      ],
      total: 1,
      limit: 50,
      offset: 0,
    };

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockAudit,
    });

    const result = await listAuditLogsPaginated({ action: "campaign_created", actor: "reviewer_1", limit: 50 });
    expect(result.items).toHaveLength(1);
    expect(result.items[0].action).toBe("campaign_created");
  });
});
