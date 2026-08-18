import { describe, expect, it } from "vitest";
import type { Campaign, EmailDraft, Lead } from "../src/domain/models.js";
import { approveDraft, rejectDraft } from "../src/services/approval.js";
import { isDuplicateLead } from "../src/services/deduplication.js";
import { createEmailDraft } from "../src/services/email-draft.js";
import { determineLanguage } from "../src/services/language.js";
import { scoreLead } from "../src/services/scoring.js";
import { InMemorySafetyRepository } from "../src/repositories/in-memory.js";
import { SmtpSender } from "../src/services/smtp.js";

const lead: Lead = {
  id: "lead-1",
  companyName: "Example Partner",
  websiteUrl: "https://example.org",
  market: "DE",
  sector: "Patient coordination",
  services: ["international patient support"],
  contacts: [{ fullName: "Max Mustermann", email: "max@example.org" }],
  websiteLanguages: ["de"],
  evidence: [
    {
      sourceUrl: "https://example.org",
      capturedAt: "2026-08-13T00:00:00.000Z",
      excerpt: "Support",
      field: "service",
    },
  ],
  createdAt: "2026-08-13T00:00:00.000Z",
  updatedAt: "2026-08-13T00:00:00.000Z",
};

const campaign: Campaign = {
  id: "campaign-1",
  name: "Germany pilot",
  market: "DE",
  defaultLanguage: "de",
  status: "draft",
  leadIds: [lead.id],
  createdAt: "2026-08-13T00:00:00.000Z",
};

describe("outreach safety", () => {
  it("prefers website language", () => {
    expect(determineLanguage(lead)).toBe("de");
  });

  it("requires explicit approval before send", async () => {
    const draft = createEmailDraft(lead, campaign, "de");
    const result = await new SmtpSender(new InMemorySafetyRepository()).sendApprovedDraft(
      draft,
      lead,
      draft.subjectOptions[0]
    );
    expect(result.status).toBe("blocked");
    expect(result.errorCode).toBe("APPROVAL_REQUIRED");
  });

  it("simulates approved sends in test mode", async () => {
    const approved = approveDraft(createEmailDraft(lead, campaign, "de"), "operator@example.test");
    const result = await new SmtpSender(new InMemorySafetyRepository()).sendApprovedDraft(
      approved,
      lead,
      approved.subjectOptions[0]
    );
    expect(result.status).toBe("simulated");
    expect(result.mode).toBe("test");
  });

  it("blocks rejected drafts from sending", async () => {
    const rejected = rejectDraft(
      createEmailDraft(lead, campaign, "de"),
      "operator@example.test",
      "Unfit sector"
    );
    expect(rejected.status).toBe("rejected");
    const result = await new SmtpSender(new InMemorySafetyRepository()).sendApprovedDraft(
      rejected,
      lead,
      rejected.subjectOptions[0]
    );
    expect(result.status).toBe("blocked");
    expect(result.errorCode).toBe("APPROVAL_REQUIRED");
  });

  it("detects duplicate website or contact email", () => {
    const copy = { ...lead, id: "lead-2", websiteUrl: "https://www.example.org/" };
    expect(isDuplicateLead(copy, [lead])).toBe(true);
  });

  it("blocks suppressed recipients", async () => {
    const safety = new InMemorySafetyRepository();
    safety.addSuppression({
      email: "max@example.org",
      reason: "opt_out",
      createdAt: new Date().toISOString(),
    });
    const draft: EmailDraft = approveDraft(
      createEmailDraft(lead, campaign, "de"),
      "operator@example.test"
    );
    expect((await new SmtpSender(safety).sendApprovedDraft(draft, lead, draft.subjectOptions[0])).errorCode).toBe(
      "SUPPRESSED"
    );
  });

  it("computes deterministic score with breakdown", () => {
    const breakdown = scoreLead(lead);
    expect(breakdown.total).toBeGreaterThan(0);
    expect(breakdown.rationale.length).toBeGreaterThan(0);
  });
});
