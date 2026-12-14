/**
 * Tests for the admin automation-blueprint api-client methods.
 *
 * External seam mocked: fetch (outbound HTTP). Everything else is real:
 * makeHttp, createClient, URL construction, the 422 -> typed
 * AutomationGraphValidationError translation (mirrors
 * automations.test.ts's own coverage of saveAutomationGraph's identical
 * shape).
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { createClient } from "./index";
import type { ClientConfig } from "./types";
import { AutomationGraphValidationError } from "./types";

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

const stubBlueprint = {
  id: "bp-1",
  display_name: "Daily Digest",
  published: false,
  instance_count: 0,
  created_at: "2026-09-04T00:00:00Z",
  updated_at: "2026-09-04T00:00:00Z",
  steps: [],
  edges: [],
  paths: [],
};

describe("admin.listBlueprints", () => {
  it("issues GET /api/admin/automation-blueprints", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse([stubBlueprint]));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    const result = await client.admin.listBlueprints();

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/automation-blueprints");
    expect((init.method as string).toUpperCase()).toBe("GET");
    expect(result).toEqual([stubBlueprint]);
  });
});

describe("admin.createBlueprint", () => {
  it("issues POST /api/admin/automation-blueprints with body", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubBlueprint, 201));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    const result = await client.admin.createBlueprint({ display_name: "Daily Digest" });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/automation-blueprints");
    expect((init.method as string).toUpperCase()).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({ display_name: "Daily Digest" });
    expect(result).toEqual(stubBlueprint);
  });
});

describe("admin.publishBlueprint / unpublishBlueprint", () => {
  it("issues POST .../{id}/publish and .../{id}/unpublish", async () => {
    const fetchMock = vi
      .fn()
      .mockImplementation(() =>
        Promise.resolve(jsonResponse({ ...stubBlueprint, published: true }))
      );
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    await client.admin.publishBlueprint("bp-1");
    await client.admin.unpublishBlueprint("bp-1");

    const urls = fetchMock.mock.calls.map((c) => c[0] as string);
    expect(urls).toEqual([
      "http://localhost:8000/api/admin/automation-blueprints/bp-1/publish",
      "http://localhost:8000/api/admin/automation-blueprints/bp-1/unpublish",
    ]);
  });
});

describe("admin.saveBlueprintGraph", () => {
  const body = {
    steps: [],
    edges: [],
    paths: [],
    version: "2026-09-04T00:00:00Z",
  };

  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn();
  });

  it("issues PUT .../{id}/graph and returns the detail on 200", async () => {
    fetchMock.mockResolvedValue(jsonResponse(stubBlueprint));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    const result = await client.admin.saveBlueprintGraph("bp-1", body);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/automation-blueprints/bp-1/graph");
    expect((init.method as string).toUpperCase()).toBe("PUT");
    expect(result).toEqual(stubBlueprint);
  });

  it("on 422, throws AutomationGraphValidationError carrying the structured issues", async () => {
    const issues = [
      {
        code: "admin_blueprint_delivery_webhook_unsupported",
        message: "Admin-authored blueprints can only use a 'delivery/chat' block today.",
        step_id: "step-1",
        edge: null,
        path_id: null,
      },
    ];
    fetchMock.mockResolvedValue(jsonResponse({ detail: issues }, 422));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    let error: unknown;
    try {
      await client.admin.saveBlueprintGraph("bp-1", body);
    } catch (e) {
      error = e;
    }

    expect(error).toBeInstanceOf(AutomationGraphValidationError);
    expect((error as AutomationGraphValidationError).issues).toEqual(issues);
  });
});

describe("admin.validateBlueprintGraph", () => {
  it("issues POST .../{id}/graph/validate and never throws on issues", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ issues: [] }));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    const result = await client.admin.validateBlueprintGraph("bp-1", {
      steps: [],
      edges: [],
      paths: [],
      version: "2026-09-04T00:00:00Z",
    });

    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/automation-blueprints/bp-1/graph/validate");
    expect(result).toEqual({ issues: [] });
  });
});

describe("admin.attachAutomationToPersona / detachAutomationFromPersona", () => {
  it("issues POST and DELETE .../personas/{id}/automations/{blueprintId}", async () => {
    const fetchMock = vi
      .fn()
      .mockImplementation(() => Promise.resolve(jsonResponse({ ...stubBlueprint })));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));

    await client.admin.attachAutomationToPersona("persona-1", "bp-1");
    await client.admin.detachAutomationFromPersona("persona-1", "bp-1");

    const calls = fetchMock.mock.calls as [string, RequestInit][];
    expect(calls[0][0]).toBe("http://localhost:8000/api/admin/personas/persona-1/automations/bp-1");
    expect((calls[0][1].method as string).toUpperCase()).toBe("POST");
    expect(calls[1][0]).toBe("http://localhost:8000/api/admin/personas/persona-1/automations/bp-1");
    expect((calls[1][1].method as string).toUpperCase()).toBe("DELETE");
  });
});

describe("admin.publishBlueprint — the persona pair check", () => {
  const issues = [
    {
      code: "persona_does_not_offer_skill",
      message: "Step 2 ('Check invoices') runs the skill 'Invoice Check', which …",
      step_id: "step-2",
      edge: null,
      path_id: null,
    },
  ];

  it("a 422 issue list from publish throws AutomationGraphValidationError", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ detail: issues }, 422));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));
    const error = await client.admin.publishBlueprint("bp-1").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(AutomationGraphValidationError);
    expect((error as AutomationGraphValidationError).issues).toEqual(issues);
  });

  it("patchBlueprint sends the display name only and has no issue translation", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ detail: issues }, 422));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));
    const error = await client.admin
      .patchBlueprint("bp-1", { display_name: "Renamed" })
      .catch((e: unknown) => e);
    expect(error).not.toBeInstanceOf(AutomationGraphValidationError);
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ display_name: "Renamed" });
  });

  it("a plain-string 422 (pydantic) stays an ApiError", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ detail: "bad" }, 422));
    const client = createClient(makeConfig({ transport: { fetch: fetchMock } }));
    const error = await client.admin.publishBlueprint("bp-1").catch((e: unknown) => e);
    expect(error).not.toBeInstanceOf(AutomationGraphValidationError);
  });
});
