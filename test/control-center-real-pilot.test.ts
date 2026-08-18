import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  runRealAIPilot,
  runRealSearchPilot,
  probeProvider,
  listPilotRuns,
} from "../src/control-center/api-client.js";

describe("Control Center Phase 5.3 Real Pilot Client", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("calls runRealAIPilot with correct payload", async () => {
    const mockResponse = {
      status: "success",
      provider: "openai",
      model: "gpt-4o-mini",
      draft_id: "draft-1",
      draft_version: 2,
      validation_status: "passed",
      validation_issues: [],
      duration_ms: 120,
      token_usage: { total_tokens: 150 },
      estimated_cost: 0.0003,
      generation_id: "gen-1",
      pilot_run_id: "run-1",
      audit_id: "aud-1",
      request_id: "req-1",
      timestamp: "2026-08-15T10:00:00Z",
    };

    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => mockResponse,
    } as Response);

    const res = await runRealAIPilot({ draft_id: "draft-1" });
    expect(res.status).toBe("success");
    expect(res.draft_version).toBe(2);
    expect(globalThis.fetch).toHaveBeenCalledWith("/ops/ai/pilot/real", expect.any(Object));
  });

  it("calls runRealSearchPilot with correct payload", async () => {
    const mockResponse = {
      status: "success",
      provider: "mock",
      query: "reha bayern",
      market: "DE",
      result_count: 3,
      accepted_candidates: 2,
      rejected_candidates: 1,
      rejection_reasons: ["INVALID_EMAIL_FORMAT"],
      evidence_count: 4,
      candidate_ids: ["cand-1", "cand-2"],
      duration_ms: 80,
      pilot_run_id: "run-2",
      audit_id: "aud-2",
      request_id: "req-2",
      timestamp: "2026-08-15T10:00:00Z",
    };

    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => mockResponse,
    } as Response);

    const res = await runRealSearchPilot({ query: "reha bayern", market: "DE", limit: 5 });
    expect(res.status).toBe("success");
    expect(res.result_count).toBe(3);
    expect(globalThis.fetch).toHaveBeenCalledWith("/ops/search/pilot/real", expect.any(Object));
  });

  it("calls listPilotRuns and probeProvider correctly", async () => {
    globalThis.fetch = vi.fn().mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => ({ runs: [], count: 0 }),
    } as Response).mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => ({
        provider: "openai",
        category: "ai",
        status: "ok",
        latency_ms: 45,
        error_code: null,
        timestamp: "2026-08-15T10:00:00Z",
      }),
    } as Response);

    const runs = await listPilotRuns(20);
    expect(runs.count).toBe(0);

    const probe = await probeProvider("openai", { category: "ai" });
    expect(probe.status).toBe("ok");
    expect(probe.provider).toBe("openai");
  });
});
