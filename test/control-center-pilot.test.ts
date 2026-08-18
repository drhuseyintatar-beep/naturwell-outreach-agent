import { describe, it, expect, beforeEach, vi } from "vitest";
import {
  runAIPilot,
  runSearchPilot,
  runDiscoveryPilot,
} from "../src/control-center/api-client.js";

describe("Control Center Pilot Operations Client", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("runAIPilot calls /ops/ai/pilot/test endpoint", async () => {
    const mockResponse = {
      provider: "openai",
      model: "gpt-4o-mini",
      generation_id: "gen-123",
      draft_version: 2,
      validation_status: "passed",
      validation_issues: [],
      duration_ms: 350,
      request_id: "req-abc",
      status: "success",
      timestamp: "2026-08-15T09:00:00Z",
    };

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockResponse,
    });

    const res = await runAIPilot({ draft_id: "d-1" });
    expect(global.fetch).toHaveBeenCalledWith("/ops/ai/pilot/test", expect.objectContaining({
      method: "POST",
      body: JSON.stringify({ draft_id: "d-1" }),
    }));
    expect(res.provider).toBe("openai");
    expect(res.status).toBe("success");
    expect(res.draft_version).toBe(2);
  });

  it("runSearchPilot calls /ops/search/pilot endpoint", async () => {
    const mockResponse = {
      provider: "serper",
      request_id: "req-xyz",
      duration_ms: 120,
      result_count: 2,
      candidate_urls: ["https://reha-klinik-a.de", "https://reha-klinik-b.de"],
      timestamp: "2026-08-15T09:00:00Z",
    };

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockResponse,
    });

    const res = await runSearchPilot({ query: "Reha", market: "DE", limit: 5 });
    expect(global.fetch).toHaveBeenCalledWith("/ops/search/pilot", expect.objectContaining({
      method: "POST",
    }));
    expect(res.provider).toBe("serper");
    expect(res.result_count).toBe(2);
    expect(res.candidate_urls.length).toBe(2);
  });

  it("runDiscoveryPilot calls /ops/discovery/pilot endpoint", async () => {
    const mockResponse = {
      run_id: "run-pilot-1",
      provider: "mock",
      request_id: "req-disc",
      duration_ms: 250,
      discovered_count: 1,
      qualified_count: 1,
      rejected_count: 0,
      candidates: [],
      timestamp: "2026-08-15T09:00:00Z",
    };

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockResponse,
    });

    const res = await runDiscoveryPilot({ query: "Clinic", market: "DE", limit: 3 });
    expect(global.fetch).toHaveBeenCalledWith("/ops/discovery/pilot", expect.objectContaining({
      method: "POST",
    }));
    expect(res.run_id).toBe("run-pilot-1");
    expect(res.discovered_count).toBe(1);
  });
});
