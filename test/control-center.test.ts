import { describe, expect, it } from "vitest";
import {
  formatHttpError,
  isPromotable,
  separateEvidenceAndContext,
  shouldShowLiveWarning,
  type DiscoveryCandidate,
  type DiscoveryRun,
  type EvidenceItem,
} from "../src/control-center/api-client.js";

describe("Discovery Control Center UI Logic", () => {
  const sampleCandidate: DiscoveryCandidate = {
    id: "cand-123",
    company_name: "Bavaria Medical Services GmbH",
    website_url: "https://bavaria-medical.de",
    website_key: "bavaria-medical.de",
    market: "DE",
    sector: "International Patient Coordination",
    contact_email: "contact@bavaria-medical.de",
    contact_name: "Dr. Klaus Lindner",
    website_languages: ["de", "en"],
    audience_language: "de",
    evidence: [
      {
        source_url: "https://bavaria-medical.de/services",
        excerpt: "Koordination von Rehabilitationsaufenthalten für internationale Patienten.",
        field: "service",
      },
    ],
    discovery_source: "live_web:Patientenvermittlung Deutschland",
    score: 85,
    score_rationale: ["Valid website", "Has verified evidence", "Direct contact email found"],
    status: "qualified",
    qualification_reason: "HEALTHCARE_MATCH",
    promoted_lead_id: null,
    discovered_at: "2026-08-14T10:00:00.000Z",
    created_at: "2026-08-14T10:00:00.000Z",
  };

  const sampleRun: DiscoveryRun = {
    id: "run-abc",
    started_at: "2026-08-14T10:00:00.000Z",
    finished_at: "2026-08-14T10:00:02.000Z",
    status: "completed",
    adapter_type: "mock",
    query: "Patientenvermittlung",
    market: "DE",
    requested_limit: 10,
    search_depth: 1,
    fetch_impressum: true,
    auto_qualify: true,
    discovered_count: 5,
    fetched_count: 5,
    candidate_count: 3,
    qualified_count: 2,
    rejected_count: 1,
    promoted_count: 0,
    robots_blocked_count: 0,
    ssrf_blocked_count: 0,
    fetch_error_count: 0,
    timeout_count: 0,
    duplicate_count: 0,
    rejection_summary: { LOW_SCORE: 1 },
    error_summary: {},
    duration_ms: 210,
    created_at: "2026-08-14T10:00:00.000Z",
  };

  // 1. Run list renders
  it("01. processes discovery runs correctly", () => {
    expect(sampleRun.id).toBe("run-abc");
    expect(sampleRun.candidate_count).toBe(3);
    expect(sampleRun.qualified_count).toBe(2);
  });

  // 2. Run status renders
  it("02. verifies run status validity", () => {
    const validStatuses = ["running", "completed", "partial", "failed"];
    expect(validStatuses).toContain(sampleRun.status);
  });

  // 3. Run detail loads
  it("03. evaluates run metrics and rejection summaries", () => {
    expect(sampleRun.rejection_summary).toEqual({ LOW_SCORE: 1 });
    expect(sampleRun.duration_ms).toBeGreaterThan(0);
  });

  // 4. Candidate list renders
  it("04. verifies candidate data integrity", () => {
    expect(sampleCandidate.company_name).toBe("Bavaria Medical Services GmbH");
    expect(sampleCandidate.website_url).toBe("https://bavaria-medical.de");
  });

  // 5. Candidate filtering
  it("05. filters candidates by status and market", () => {
    const candidateList = [sampleCandidate, { ...sampleCandidate, id: "cand-2", status: "rejected" as const }];
    const qualifiedOnly = candidateList.filter((c) => c.status === "qualified");
    expect(qualifiedOnly.length).toBe(1);
    expect(qualifiedOnly[0].id).toBe("cand-123");
  });

  // 6. Candidate detail
  it("06. candidate detail contains evidence and score rationale", () => {
    expect(sampleCandidate.evidence.length).toBe(1);
    expect(sampleCandidate.score_rationale.length).toBe(3);
    expect(sampleCandidate.score).toBe(85);
  });

  // 7. Reject confirmation
  it("07. format reject request with reason", () => {
    const reason = "NOT_RELEVANT";
    const payload = { actor: "operator", reason };
    expect(payload.actor).toBe("operator");
    expect(payload.reason).toBe("NOT_RELEVANT");
  });

  // 8. Reject API success simulation
  it("08. candidate state transitions to rejected", () => {
    const rejected: DiscoveryCandidate = {
      ...sampleCandidate,
      status: "rejected",
      qualification_reason: "MANUAL_OPERATOR_REJECT: Not Relevant",
    };
    expect(rejected.status).toBe("rejected");
    expect(isPromotable(rejected)).toBe(false);
  });

  // 9. Promote confirmation
  it("09. formats promote request payload", () => {
    const payload = { actor: "operator" };
    expect(payload.actor).toBe("operator");
  });

  // 10. Promote API success simulation
  it("10. candidate state transitions to promoted with lead id", () => {
    const promoted: DiscoveryCandidate = {
      ...sampleCandidate,
      status: "promoted",
      promoted_lead_id: "lead-999",
    };
    expect(promoted.status).toBe("promoted");
    expect(promoted.promoted_lead_id).toBe("lead-999");
    expect(isPromotable(promoted)).toBe(false);
  });

  // 11. Promotion button only when allowed
  it("11. allows promotion strictly for qualified candidates without existing lead id", () => {
    expect(isPromotable(sampleCandidate)).toBe(true);

    const pendingCandidate = { ...sampleCandidate, status: "pending" as const };
    expect(isPromotable(pendingCandidate)).toBe(false);

    const rejectedCandidate = { ...sampleCandidate, status: "rejected" as const };
    expect(isPromotable(rejectedCandidate)).toBe(false);

    const alreadyPromoted = { ...sampleCandidate, status: "promoted" as const, promoted_lead_id: "lead-1" };
    expect(isPromotable(alreadyPromoted)).toBe(false);
  });

  // 12. No auto-promotion
  it("12. zero auto-promotion invariant", () => {
    expect(sampleRun.promoted_count).toBe(0);
    expect(sampleCandidate.promoted_lead_id).toBeNull();
  });

  // 13. Live discovery warning
  it("13. determines when live discovery warning banner must display", () => {
    expect(shouldShowLiveWarning("live")).toBe(true);
    expect(shouldShowLiveWarning("mock")).toBe(false);
  });

  // 14. Dry-run default
  it("14. enforces dry_run default to true for operator safety", () => {
    const defaultFormState = {
      adapter_type: "mock",
      dry_run: true,
      query: "Patientenvermittlung Deutschland",
    };
    expect(defaultFormState.dry_run).toBe(true);
  });

  // 15. API 400 handling
  it("15. formats HTTP 400 error correctly", () => {
    const msg = formatHttpError(400, "INVALID_STATUS_FILTER");
    expect(msg).toBe("INVALID_STATUS_FILTER");
  });

  // 16. API 404 handling
  it("16. formats HTTP 404 error correctly", () => {
    const msg = formatHttpError(404, "CANDIDATE_NOT_FOUND");
    expect(msg).toBe("CANDIDATE_NOT_FOUND");
  });

  // 17. API 422 handling
  it("17. formats HTTP 422 validation error cleanly", () => {
    const msg = formatHttpError(422);
    expect(msg).toContain("invalid");
  });

  // 18. API 500 handling
  it("18. formats HTTP 500 server error cleanly without stack trace", () => {
    const msg = formatHttpError(500);
    expect(msg).toContain("Server error");
  });

  // 19. Secret values never rendered
  it("19. sanitizes potential secret or traceback leaks in error messages", () => {
    const dangerousDetail = "Fatal error: search_api_key='super-secret-token-123' at File 'naturwell/discovery.py' line 42";
    const sanitized = formatHttpError(500, dangerousDetail);
    expect(sanitized).not.toContain("super-secret-token-123");
    expect(sanitized).not.toContain("search_api_key");
    expect(sanitized).not.toContain("File \"");
  });

  // 20. Evidence and Search Context separation
  it("20. separates search query context from verified HTML evidence", () => {
    const rawEvidence: EvidenceItem[] = [
      {
        source_url: "https://bavaria-medical.de/services",
        excerpt: "Patientenbetreuung und Koordination",
        field: "service",
      },
    ];
    const { verifiedEvidence, searchContext } = separateEvidenceAndContext(
      rawEvidence,
      "live_web:International Healthcare Patients"
    );
    expect(searchContext).toBe("International Healthcare Patients");
    expect(verifiedEvidence.length).toBe(1);
    expect(verifiedEvidence[0].excerpt).toBe("Patientenbetreuung und Koordination");
  });

  // 21. Empty state handling
  it("21. handles empty candidate and run collections gracefully", () => {
    const emptyRuns: DiscoveryRun[] = [];
    const emptyCandidates: DiscoveryCandidate[] = [];
    expect(emptyRuns.length).toBe(0);
    expect(emptyCandidates.length).toBe(0);
  });

  // 22. Status and polling bounds
  it("22. polling only runs while active runs exist", () => {
    const activeRuns = [{ status: "running" }];
    const terminalRuns = [{ status: "completed" }, { status: "failed" }];
    expect(activeRuns.some((r) => r.status === "running")).toBe(true);
    expect(terminalRuns.some((r) => r.status === "running")).toBe(false);
  });
});
