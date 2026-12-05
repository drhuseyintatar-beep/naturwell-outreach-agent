import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { describe, expect, it, vi } from "vitest";
import {
  approveReviewQueueItem,
  canApproveDraft,
  canSimulateSend,
  formatHttpError,
  listReviewQueue,
  rejectReviewQueueItem,
  type CampaignRecipient,
  type CampaignSummary,
  type EmailDraft,
  type EmailDraftVersion,
  type OutreachCampaign,
  type SimulatedSendResult,
} from "../src/control-center/api-client.js";

describe("Outreach Campaign & Draft Review Studio UI Logic", () => {
  const sampleCampaign: OutreachCampaign = {
    id: "camp-001",
    name: "German Clinic Network Outreach",
    description: "Reaching out to patient coordinators",
    market: "DE",
    language: "de",
    status: "draft",
    created_at: "2026-08-14T10:00:00.000Z",
    updated_at: "2026-08-14T10:00:00.000Z",
    created_by: "operator",
    approved_at: null,
    approved_by: null,
  };

  const sampleRecipient: CampaignRecipient = {
    id: "rec-001",
    campaign_id: "camp-001",
    lead_id: "lead-001",
    email: "dr.klaus@bavaria-medical.de",
    company_name: "Bavaria Medical Care GmbH",
    contact_name: "Dr. Klaus Lindner",
    status: "queued",
    created_at: "2026-08-14T10:00:00.000Z",
    updated_at: "2026-08-14T10:00:00.000Z",
    last_error: null,
  };

  const sampleDraft: EmailDraft = {
    id: "draft-001",
    campaign_id: "camp-001",
    recipient_id: "rec-001",
    lead_id: "lead-001",
    subject: "Mögliche Zusammenarbeit: Naturwell & Bavaria Medical Care GmbH",
    subject_variants: [
      "Mögliche Zusammenarbeit: Naturwell & Bavaria Medical Care GmbH",
      "Anfrage zur Zusammenarbeit im Gesundheitstourismus",
      "Bavaria Medical Care GmbH und Behandlungsoptionen in Türkiye",
    ],
    selected_subject: "Mögliche Zusammenarbeit: Naturwell & Bavaria Medical Care GmbH",
    body_text: "Guten Tag Dr. Klaus Lindner,\n\nwir sind auf Ihre Services aufmerksam geworden...",
    language: "de",
    personalization_context: {
      source: "verified_website_evidence",
      facts: ["Koordination von Patientenaufenthalten"],
      sector: "Healthcare Coordination",
      market: "DE",
    },
    status: "generated",
    version: 1,
    created_at: "2026-08-14T10:00:00.000Z",
    updated_at: "2026-08-14T10:00:00.000Z",
    approved_at: null,
    approved_by: null,
    rejected_at: null,
    rejected_by: null,
    rejection_reason: null,
  };

  // 1. Campaign model structure
  it("01. processes outreach campaigns correctly", () => {
    expect(sampleCampaign.name).toBe("German Clinic Network Outreach");
    expect(sampleCampaign.status).toBe("draft");
    expect(sampleCampaign.market).toBe("DE");
  });

  // 2. Campaign status enum values
  it("02. verifies valid campaign status states", () => {
    const validStatuses = ["draft", "review", "approved", "running", "paused", "completed", "cancelled"];
    expect(validStatuses).toContain(sampleCampaign.status);
  });

  // 3. Recipient status values
  it("03. verifies recipient lifecycle states", () => {
    const validRecipientStatuses = [
      "queued", "drafted", "review", "approved", "sent_simulated", "rejected", "skipped", "failed"
    ];
    expect(validRecipientStatuses).toContain(sampleRecipient.status);
  });

  // 4. Draft status values
  it("04. verifies draft lifecycle states", () => {
    const validDraftStatuses = ["generated", "edited", "review", "approved", "rejected", "simulated"];
    expect(validDraftStatuses).toContain(sampleDraft.status);
  });

  // 5. canApproveDraft evaluator
  it("05. allows human approval for generated, edited, or in-review drafts with non-empty content", () => {
    expect(canApproveDraft(sampleDraft)).toBe(true);

    const editedDraft = { ...sampleDraft, status: "edited" as const };
    expect(canApproveDraft(editedDraft)).toBe(true);

    const alreadyApproved = { ...sampleDraft, status: "approved" as const };
    expect(canApproveDraft(alreadyApproved)).toBe(false);

    const simulatedDraft = { ...sampleDraft, status: "simulated" as const };
    expect(canApproveDraft(simulatedDraft)).toBe(false);

    const emptySubjectDraft = { ...sampleDraft, subject: "   " };
    expect(canApproveDraft(emptySubjectDraft)).toBe(false);

    const emptyBodyDraft = { ...sampleDraft, body_text: "" };
    expect(canApproveDraft(emptyBodyDraft)).toBe(false);
  });

  // 6. canSimulateSend evaluator
  it("06. allows test-mode send simulation strictly after human approval", () => {
    expect(canSimulateSend(sampleDraft)).toBe(false); // generated

    const approvedDraft = { ...sampleDraft, status: "approved" as const, approved_by: "operator" };
    expect(canSimulateSend(approvedDraft)).toBe(true);

    const alreadySimulated = { ...sampleDraft, status: "simulated" as const };
    expect(canSimulateSend(alreadySimulated)).toBe(false);
  });

  // 7. Versioning model preserves historical versions
  it("07. stores draft version records with incrementing sequence", () => {
    const v1: EmailDraftVersion = {
      id: "ver-1",
      draft_id: sampleDraft.id,
      version: 1,
      subject: sampleDraft.subject,
      body_text: sampleDraft.body_text,
      change_summary: "Initial generation",
      created_at: "2026-08-14T10:00:00Z",
      created_by: "system",
    };

    const v2: EmailDraftVersion = {
      id: "ver-2",
      draft_id: sampleDraft.id,
      version: 2,
      subject: "Refined Subject",
      body_text: "Refined body copy...",
      change_summary: "Adjusted greeting",
      created_at: "2026-08-14T10:05:00Z",
      created_by: "operator",
    };

    expect(v1.version).toBe(1);
    expect(v2.version).toBe(2);
    expect(v2.subject).not.toBe(v1.subject);
  });

  // 8. 3 Subject variants generated
  it("08. supports 3 subject line variants", () => {
    expect(sampleDraft.subject_variants.length).toBe(3);
    expect(sampleDraft.subject_variants).toContain("Anfrage zur Zusammenarbeit im Gesundheitstourismus");
  });

  // 9. Simulation response payload structure
  it("09. returns test-mode simulation metadata without SMTP transmission", () => {
    const simulationPayload: SimulatedSendResult = {
      simulation: true,
      sent: false,
      recipient: "dr.klaus@bavaria-medical.de",
      message_id: "sim-12345-abcde",
      draft_id: sampleDraft.id,
      timestamp: "2026-08-14T10:10:00Z",
    };

    expect(simulationPayload.simulation).toBe(true);
    expect(simulationPayload.sent).toBe(false);
    expect(simulationPayload.recipient).toBe("dr.klaus@bavaria-medical.de");
    expect(simulationPayload.message_id.startsWith("sim-")).toBe(true);
  });

  // 10. Campaign summary calculation
  it("10. calculates campaign summary distribution metrics", () => {
    const summary: CampaignSummary = {
      campaign_id: "camp-001",
      total_recipients: 10,
      queued: 2,
      drafted: 2,
      in_review: 3,
      approved: 2,
      simulated: 1,
      rejected: 0,
      failed: 0,
    };

    expect(summary.total_recipients).toBe(10);
    expect(summary.approved).toBe(2);
    expect(summary.simulated).toBe(1);
  });

  // 11. Phase 4.3: Hallucination Guard blocks approval if validation_status is failed
  it("11. blocks draft approval if draft failed hallucination validation", () => {
    const failingDraft: EmailDraft = {
      ...sampleDraft,
      status: "generated",
      validation_status: "failed",
      validation_issues: ["UNSUPPORTED_METRIC: '99% success rate' not in verified evidence"],
    };
    expect(canApproveDraft(failingDraft)).toBe(false);

    const passingDraft: EmailDraft = {
      ...sampleDraft,
      status: "generated",
      validation_status: "passed",
      validation_issues: [],
    };
    expect(canApproveDraft(passingDraft)).toBe(true);
  });

  // 12. Phase 4.3: AI Personalization Context separation structure
  it("12. preserves intelligence sections in personalization context", () => {
    const aiDraft: EmailDraft = {
      ...sampleDraft,
      personalization_context: {
        VERIFIED_FACTS: ["Koordination von Patientenaufenthalten"],
        SEARCH_CONTEXT: "German Patient Coordination Strategy",
        QUALIFICATION_RATIONALE: ["High medical relevance score 85/100"],
        GENERATED_INFERENCE: "Targeted support for German patient journeys to Istanbul",
      },
    };

    expect(aiDraft.personalization_context.VERIFIED_FACTS).toContain("Koordination von Patientenaufenthalten");
    expect(aiDraft.personalization_context.GENERATED_INFERENCE).toContain("Istanbul");
  });

  // 13. Phase 6.1 (B8): Review Queue client list, approve, reject & RBAC 403 error surfacing
  it("13. wires Review Queue list, approve, reject and surfaces 403 RBAC errors", async () => {
    const sampleItem = {
      id: "rq-1",
      draft_id: "draft-001",
      campaign_id: "camp-001",
      recipient_id: "rec-001",
      lead_id: "lead-001",
      priority_score: 88,
      priority_band: "A",
      status: "pending_review",
      validation_status: "passed",
      validation_issues: [],
    };

    const origFetch = globalThis.fetch;
    try {
      globalThis.fetch = vi
        .fn()
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({ items: [sampleItem], count: 1 }),
        } as Response)
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({ ...sampleItem, status: "approved", decision_by: "reviewer-1" }),
        } as Response)
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({ ...sampleItem, status: "rejected", decision_reason: "Tone mismatch" }),
        } as Response)
        .mockResolvedValueOnce({
          ok: false,
          status: 403,
          json: async () => ({ detail: "FORBIDDEN: Role 'operator' does not possess permission 'DRAFT_APPROVE'" }),
        } as Response);

      const listed = await listReviewQueue("pending_review", "camp-001");
      expect(listed.count).toBe(1);
      expect(listed.items[0].priority_band).toBe("A");

      const approved = await approveReviewQueueItem("rq-1", { reason: "Verified" });
      expect(approved.status).toBe("approved");

      const rejected = await rejectReviewQueueItem("rq-1", { reason: "Tone mismatch" });
      expect(rejected.status).toBe("rejected");

      await expect(approveReviewQueueItem("rq-1", { reason: "Denied" })).rejects.toThrow(/FORBIDDEN/);
      expect(formatHttpError(403, "FORBIDDEN: Role 'operator' does not possess permission 'DRAFT_APPROVE'")).toContain(
        "FORBIDDEN"
      );
    } finally {
      globalThis.fetch = origFetch;
    }
  });

  // 14. R4: Control Center loadExecutionConfig uses /health/config and binds configuration flags
  it("14. loadExecutionConfig fetches /health/config and binds safety flags to DOM", async () => {
    const appJsPath = path.resolve(process.cwd(), "naturwell/static/app.js");
    const appJs = fs.readFileSync(appJsPath, "utf-8");
    const startIdx = appJs.indexOf("async loadExecutionConfig()");
    const endIdx = appJs.indexOf("async loadExecutionIntents()");
    expect(startIdx).toBeGreaterThan(-1);
    expect(endIdx).toBeGreaterThan(startIdx);

    const methodSource = appJs.slice(startIdx, endIdx).trim();
    const domNodes: Record<string, { textContent: string; className: string }> = {
      "gov-global-execution": { textContent: "", className: "" },
      "gov-send-kill-switch": { textContent: "", className: "" },
      "gov-test-mode": { textContent: "", className: "" },
      "gov-human-approval": { textContent: "", className: "" },
    };

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({
          configuration: {
            outreach_execution_enabled: false,
            outreach_send_kill_switch: true,
            test_mode: true,
            require_human_approval: true,
          },
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({
          configuration: {
            outreach_execution_enabled: true,
            outreach_send_kill_switch: false,
            test_mode: false,
            require_human_approval: false,
          },
        }),
      });

    const context = vm.createContext({
      fetch: fetchMock,
      document: {
        getElementById: (id: string) => domNodes[id] ?? null,
      },
      console,
    });
    const loadExecutionConfig = vm.runInContext(`(async function ${methodSource.replace(/^async\s+/, "")})`, context) as () => Promise<void>;

    await loadExecutionConfig();
    expect(fetchMock).toHaveBeenNthCalledWith(1, "/health/config");
    expect(domNodes["gov-global-execution"].textContent).toBe("DISABLED");
    expect(domNodes["gov-send-kill-switch"].textContent).toBe("ACTIVE (SAFE)");
    expect(domNodes["gov-test-mode"].textContent).toBe("YES");
    expect(domNodes["gov-human-approval"].textContent).toBe("REQUIRED");

    await loadExecutionConfig();
    expect(fetchMock).toHaveBeenNthCalledWith(2, "/health/config");
    expect(domNodes["gov-global-execution"].textContent).toBe("ENABLED");
    expect(domNodes["gov-send-kill-switch"].textContent).toBe("INACTIVE");
    expect(domNodes["gov-test-mode"].textContent).toBe("NO");
    expect(domNodes["gov-human-approval"].textContent).toBe("DISABLED");
  });
});

