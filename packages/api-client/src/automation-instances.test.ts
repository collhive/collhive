/**
 * Tests for the user-facing `/api/automations/blueprints*` + run-history
 * api-client methods — the blueprint strip's
 * (`listBlueprints`), enable flow's (`enableBlueprint`), and instance
 * detail's (`disableBlueprint`/`updateInstance`/`deleteInstance`/
 * `runInstance`/`resumeInstance`/`listAutomationRuns`) data source.
 *
 * External seam mocked: fetch (outbound HTTP). Everything else is real:
 * makeHttp, createClient, URL/method/body construction — mirrors
 * automation-blueprints.test.ts's own coverage shape for the admin surface.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { createClient } from "./index";
import type { ClientConfig } from "./types";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(data), {
    status,
    headers: status === 204 ? {} : { "Content-Type": "application/json" },
  });
}

function makeConfig(overrides: Partial<ClientConfig> = {}): ClientConfig {
  return {
    baseUrl: "http://localhost:8000",
    getToken: () => "test-token",
    ...overrides,
  };
}

const stubBlueprintOut = {
  id: "bp-1",
  display_name: "Daily Digest",
  created_at: "2026-09-04T00:00:00Z",
  updated_at: "2026-09-04T00:00:00Z",
  published: true,
  enabled_for_me: false,
  instance_id: null,
  enableable: true,
  enableable_reason: null,
  steps: [],
  edges: [],
  paths: [],
  persona_ids: [],
};

const stubAutomationOut = {
  id: "bp-1",
  instance_id: "inst-1",
  blueprint_id: "bp-1",
  display_name: "Daily Digest",
  enabled: true,
  status: "active",
  created_at: "2026-09-04T00:00:00Z",
  updated_at: "2026-09-04T00:00:00Z",
  steps: [],
  edges: [],
  paths: [],
};

describe("listBlueprints", () => {
  it("issues GET /api/automations/blueprints", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse([stubBlueprintOut]));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    const result = await client.listBlueprints();

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/blueprints");
    expect((init.method as string).toUpperCase()).toBe("GET");
    expect(result).toEqual([stubBlueprintOut]);
  });
});

describe("enableBlueprint", () => {
  it("issues POST .../blueprints/{id}/enable with an optional body", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubAutomationOut));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    const result = await client.enableBlueprint("bp-1", { params: {} });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/blueprints/bp-1/enable");
    expect((init.method as string).toUpperCase()).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({ params: {} });
    expect(result).toEqual(stubAutomationOut);
  });

  it("omits the body when none is given", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubAutomationOut));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    await client.enableBlueprint("bp-1");

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(init.body).toBeUndefined();
  });
});

describe("disableBlueprint", () => {
  it("issues DELETE .../blueprints/{id}/enable", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(undefined, 204));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    await client.disableBlueprint("bp-1");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/blueprints/bp-1/enable");
    expect((init.method as string).toUpperCase()).toBe("DELETE");
  });
});

describe("updateInstance", () => {
  it("issues PATCH .../blueprints/{id}/instance with the body", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubAutomationOut));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    const result = await client.updateInstance("bp-1", { enabled: false });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/blueprints/bp-1/instance");
    expect((init.method as string).toUpperCase()).toBe("PATCH");
    expect(JSON.parse(init.body as string)).toEqual({ enabled: false });
    expect(result).toEqual(stubAutomationOut);
  });
});

describe("deleteInstance", () => {
  it("issues DELETE .../blueprints/{id}/instance", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(undefined, 204));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    await client.deleteInstance("bp-1");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/blueprints/bp-1/instance");
    expect((init.method as string).toUpperCase()).toBe("DELETE");
  });
});

describe("runInstance", () => {
  it("issues POST .../blueprints/{id}/instance/run", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(jsonResponse({ automation_id: "bp-1", status: "started" }, 202));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    const result = await client.runInstance("bp-1");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/blueprints/bp-1/instance/run");
    expect((init.method as string).toUpperCase()).toBe("POST");
    expect(result).toEqual({ automation_id: "bp-1", status: "started" });
  });
});

describe("resumeInstance", () => {
  it("issues POST .../blueprints/{id}/instance/resume", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubAutomationOut));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    const result = await client.resumeInstance("bp-1");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/blueprints/bp-1/instance/resume");
    expect((init.method as string).toUpperCase()).toBe("POST");
    expect(result).toEqual(stubAutomationOut);
  });
});

describe("listAutomationRuns", () => {
  const stubRun = {
    id: "run-1",
    trigger: "scheduled",
    started_at: "2026-09-04T09:00:00Z",
    finished_at: "2026-09-04T09:01:00Z",
    status: "success",
    error: null,
    token_usage: { input_tokens: 100, output_tokens: 50 },
    conversation_id: "conv-1",
  };

  it("issues GET /api/automations/{id}/runs", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse([stubRun]));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    const result = await client.listAutomationRuns("auto-1");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/auto-1/runs");
    expect((init.method as string).toUpperCase()).toBe("GET");
    expect(result).toEqual([stubRun]);
  });

  it("forwards a limit query param when given", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse([stubRun]));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    await client.listAutomationRuns("auto-1", { limit: 5 });

    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/auto-1/runs?limit=5");
  });
});

// Sanity: fetch is reset between tests, mirroring automation-blueprints.test.ts.
beforeEach(() => {
  vi.clearAllMocks();
});
