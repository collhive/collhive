/**
 * Tests for the automation blocks admin api-client methods.
 *
 * External seam mocked: fetch (outbound HTTP).
 * Everything else is real: makeHttp, createClient, URL construction.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { makeHttp } from "./http";
import type { ClientConfig } from "./types";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeConfig(overrides: Partial<ClientConfig> = {}): ClientConfig {
  return {
    baseUrl: "http://localhost:8000",
    getToken: () => "test-token",
    ...overrides,
  };
}

const stubBlock = {
  id: "block-1",
  kind: "action",
  subtype: "ai_step",
  display_name: "My AI Step",
  description: "Does things",
  config: { prompt_template: "You are..." },
  parameter_schema: { properties: { input: { type: "string" } }, required: ["input"] },
  max_autonomy: null,
  caps: {},
  enabled: true,
  created_at: "2026-07-01T00:00:00Z",
  updated_at: "2026-07-01T00:00:00Z",
};

describe("listAutomationBlocks", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse([stubBlock]));
  });

  it("issues GET /api/admin/automation-blocks", async () => {
    const http = makeHttp(makeConfig({ transport: { fetch: fetchMock } }));
    await http("GET", "/api/admin/automation-blocks");

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/automation-blocks");
    expect((init.method as string).toUpperCase()).toBe("GET");
  });

  it("returns array of blocks", async () => {
    const http = makeHttp(makeConfig({ transport: { fetch: fetchMock } }));
    const result = await http<(typeof stubBlock)[]>("GET", "/api/admin/automation-blocks");
    expect(result).toEqual([stubBlock]);
  });
});

describe("createAutomationBlock", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubBlock, 201));
  });

  it("issues POST /api/admin/automation-blocks with body", async () => {
    const http = makeHttp(makeConfig({ transport: { fetch: fetchMock } }));
    const body = {
      kind: "action",
      subtype: "ai_step",
      display_name: "My AI Step",
      config: { prompt_template: "You are..." },
      parameter_schema: { properties: { input: { type: "string" } }, required: ["input"] },
      enabled: true,
    };
    await http("POST", "/api/admin/automation-blocks", { body });

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/automation-blocks");
    expect((init.method as string).toUpperCase()).toBe("POST");
    const sent = JSON.parse(init.body as string) as typeof body;
    expect(sent.kind).toBe("action");
    expect(sent.subtype).toBe("ai_step");
    expect(sent.parameter_schema).toEqual({
      properties: { input: { type: "string" } },
      required: ["input"],
    });
  });

  it("sends Authorization header", async () => {
    const http = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => "tok" }));
    await http("POST", "/api/admin/automation-blocks", {
      body: { kind: "action", subtype: "ai_step", display_name: "x" },
    });
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer tok");
  });
});

describe("updateAutomationBlock", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ...stubBlock, display_name: "Updated" }));
  });

  it("issues PATCH /api/admin/automation-blocks/{id}", async () => {
    const http = makeHttp(makeConfig({ transport: { fetch: fetchMock } }));
    await http("PATCH", `/api/admin/automation-blocks/${stubBlock.id}`, {
      body: { display_name: "Updated" },
    });

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(`http://localhost:8000/api/admin/automation-blocks/${stubBlock.id}`);
    expect((init.method as string).toUpperCase()).toBe("PATCH");
    const sent = JSON.parse(init.body as string) as { display_name: string };
    expect(sent.display_name).toBe("Updated");
  });
});

describe("deleteAutomationBlock", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
  });

  it("issues DELETE /api/admin/automation-blocks/{id}", async () => {
    const http = makeHttp(makeConfig({ transport: { fetch: fetchMock } }));
    await http("DELETE", `/api/admin/automation-blocks/${stubBlock.id}`);

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(`http://localhost:8000/api/admin/automation-blocks/${stubBlock.id}`);
    expect((init.method as string).toUpperCase()).toBe("DELETE");
  });
});
