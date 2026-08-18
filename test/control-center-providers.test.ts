import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  getProviderHealth,
  getProviderOps,
  resetProviderCircuit,
  ProviderHealthResponse,
  ProviderOpsResponse,
  ProviderCircuitResetResponse,
} from "../src/control-center/api-client.js";

describe("Phase 5.1 Controlled External Provider Integration & Ops Client Tests", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it("fetches provider health summary successfully", async () => {
    const mockHealth: ProviderHealthResponse = {
      providers: [
        {
          provider: "mock",
          category: "ai",
          enabled: true,
          configured: true,
          available: true,
          state: "healthy",
          circuit_state: "CLOSED",
          last_error_code: null,
          last_success_at: "2026-08-15T09:00:00Z",
          failure_count: 0,
          updated_at: "2026-08-15T09:00:00Z",
        },
        {
          provider: "openai",
          category: "ai",
          enabled: false,
          configured: false,
          available: false,
          state: "disabled",
          circuit_state: "CLOSED",
          last_error_code: null,
          last_success_at: null,
          failure_count: 0,
          updated_at: "2026-08-15T09:00:00Z",
        },
      ],
      timestamp: "2026-08-15T09:00:00Z",
    };

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockHealth,
    } as any);

    const result = await getProviderHealth("http://localhost:8000");
    expect(result.providers).toHaveLength(2);
    expect(result.providers[0].provider).toBe("mock");
    expect(result.providers[0].state).toBe("healthy");
    expect(result.providers[1].provider).toBe("openai");
    expect(result.providers[1].state).toBe("disabled");
  });

  it("fetches provider operations data including circuits and events", async () => {
    const mockOps: ProviderOpsResponse = {
      providers: [
        {
          name: "mock",
          category: "ai",
          enabled: true,
          circuit: { state: "CLOSED", failure_count: 0 },
        },
      ],
      health: [],
      recent_events: [
        {
          id: "evt-1",
          provider: "mock",
          category: "ai",
          operation: "generate",
          request_id: "req-1",
          duration_ms: 15,
          success: true,
          error_code: null,
          retry_count: 0,
          fallback_used: false,
          created_at: "2026-08-15T09:00:00Z",
        },
      ],
      timestamp: "2026-08-15T09:00:00Z",
    };

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockOps,
    } as any);

    const result = await getProviderOps("http://localhost:8000");
    expect(result.providers).toHaveLength(1);
    expect(result.recent_events).toHaveLength(1);
    expect(result.recent_events[0].success).toBe(true);
  });

  it("resets provider circuit breaker", async () => {
    const mockReset: ProviderCircuitResetResponse = {
      provider: "openai",
      status: "success",
      reset: true,
      timestamp: "2026-08-15T09:05:00Z",
    };

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => mockReset,
    } as any);

    const result = await resetProviderCircuit("openai", "ai", "http://localhost:8000");
    expect(result.provider).toBe("openai");
    expect(result.reset).toBe(true);
    expect(global.fetch).toHaveBeenCalledWith(
      "http://localhost:8000/ops/providers/openai/reset-circuit?category=ai",
      { method: "POST" }
    );
  });
});
