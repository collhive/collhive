/**
 * Sociable tests for the automations api-client methods.
 *
 * External seam mocked: fetch (outbound HTTP).
 * Everything else is real: makeHttp, createClient, URL construction.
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

function makeConfig(fetchMock: ReturnType<typeof vi.fn>): ClientConfig {
  return {
    baseUrl: "http://localhost:8000",
    getToken: () => "test-token",
    transport: { fetch: fetchMock },
  };
}

const stubBlock = {
  id: "block-1",
  display_name: "Daily Digest",
  description: "Sends a daily AI digest",
  parameter_schema: {
    type: "object",
    properties: { focus: { type: "string", title: "Focus" } },
    required: ["focus"],
  },
  max_autonomy: null,
};

const stubAutomation = {
  id: "auto-1",
  display_name: "My Digest",
  enabled: true,
  status: "active",
  last_run_at: null,
  created_at: "2026-07-01T00:00:00Z",
  updated_at: "2026-07-01T00:00:00Z",
  steps: [
    {
      id: "step-1",
      block_id: "block-1",
      role: "trigger",
      position: 0,
      params: { cron: "0 8 * * *" },
      next_run_at: null,
    },
    {
      id: "step-2",
      block_id: "block-1",
      role: "action",
      position: 1,
      params: { focus: "sales" },
      next_run_at: null,
    },
  ],
};

describe("listAutomationBlocks — persona scope", () => {
  it("adds automation_id / persona_id to the query when a scope is given", async () => {
    const fetchMock = vi.fn().mockImplementation(async () => jsonResponse([]));
    const client = createClient(makeConfig(fetchMock));
    await client.listAutomationBlocks("action", { automation_id: "auto-1" });
    await client.listAutomationBlocks("action", { persona_id: "persona-1" });
    const urls = fetchMock.mock.calls.map((c) => c[0] as string);
    expect(urls[0]).toBe(
      "http://localhost:8000/api/automations/blocks?kind=action&automation_id=auto-1"
    );
    expect(urls[1]).toBe(
      "http://localhost:8000/api/automations/blocks?kind=action&persona_id=persona-1"
    );
  });
});

describe("listAutomationPersonalSkills", () => {
  it("issues GET /api/automations/{id}/personal-skills", async () => {
    const options = [{ skill_id: "s1", display_name: "Mine", block_id: "b", persona_id: "p" }];
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(options));
    const client = createClient(makeConfig(fetchMock));
    const result = await client.listAutomationPersonalSkills("auto-1");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/auto-1/personal-skills");
    expect((init.method as string).toUpperCase()).toBe("GET");
    expect(result).toEqual(options);
  });
});

describe("listAutomationBlocks", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse([stubBlock]));
  });

  it("issues GET /api/automations/blocks with the action default when called with no args", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.listAutomationBlocks();

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/blocks?kind=action");
    expect((init.method as string).toUpperCase()).toBe("GET");
  });

  it("returns the array of blocks", async () => {
    const client = createClient(makeConfig(fetchMock));
    const result = await client.listAutomationBlocks();
    expect(result).toEqual([stubBlock]);
  });

  it("issues GET /api/automations/blocks?kind=trigger when called with 'trigger'", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.listAutomationBlocks("trigger");

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/blocks?kind=trigger");
    expect((init.method as string).toUpperCase()).toBe("GET");
  });

  it("issues GET /api/automations/blocks?kind=delivery when called with 'delivery'", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.listAutomationBlocks("delivery");

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/blocks?kind=delivery");
    expect((init.method as string).toUpperCase()).toBe("GET");
  });
});

describe("listAutomations", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse([stubAutomation]));
  });

  it("issues GET /api/automations", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.listAutomations();

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations");
    expect((init.method as string).toUpperCase()).toBe("GET");
  });

  it("returns the array of automations", async () => {
    const client = createClient(makeConfig(fetchMock));
    const result = await client.listAutomations();
    expect(result).toEqual([stubAutomation]);
  });
});

describe("listAutomationDeliveries", () => {
  const stubDelivery = {
    id: "delivery-1",
    conversation_id: "conv-1",
    persona_id: "persona-1",
    display_name: "Daily Digest",
    run_at: "2026-08-24T09:00:00Z",
    message_count: 3,
  };
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse([stubDelivery]));
  });

  it("issues GET /api/automations/deliveries with no query when called bare", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.listAutomationDeliveries();

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/deliveries");
    expect((init.method as string).toUpperCase()).toBe("GET");
  });

  it("passes limit as a query param", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.listAutomationDeliveries({ limit: 5 });

    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/deliveries?limit=5");
  });

  it("returns the array of deliveries", async () => {
    const client = createClient(makeConfig(fetchMock));
    const result = await client.listAutomationDeliveries();
    expect(result).toEqual([stubDelivery]);
  });
});

describe("createAutomation", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubAutomation));
  });

  // trigger_block_id/delivery_block_id are REQUIRED on AutomationCreate
  // (there is no backend seeded-default fallback any more),
  // so every body fixture below names both explicitly.
  it("issues POST /api/automations with the body", async () => {
    const client = createClient(makeConfig(fetchMock));
    const body = {
      display_name: "My Digest",
      persona_id: "persona-1",
      trigger_block_id: "trigger-block-1",
      action_block_id: "block-1",
      action_params: { focus: "sales" },
      schedule: { cron: "0 8 * * *" },
      delivery_block_id: "delivery-block-1",
    };
    await client.createAutomation(body);

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations");
    expect((init.method as string).toUpperCase()).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual(body);
  });

  it("returns the created automation", async () => {
    const client = createClient(makeConfig(fetchMock));
    const result = await client.createAutomation({
      display_name: "My Digest",
      persona_id: "persona-1",
      trigger_block_id: "trigger-block-1",
      action_block_id: "block-1",
      action_params: { focus: "sales" },
      schedule: { cron: "0 8 * * *" },
      delivery_block_id: "delivery-block-1",
    });
    expect(result).toEqual(stubAutomation);
  });

  it("includes delivery_block_id in the body (required)", async () => {
    const client = createClient(makeConfig(fetchMock));
    const body = {
      display_name: "My Digest",
      persona_id: "persona-1",
      trigger_block_id: "trigger-block-1",
      action_block_id: "block-1",
      action_params: { focus: "sales" },
      schedule: { cron: "0 8 * * *" },
      delivery_block_id: "delivery-block-1",
    };
    await client.createAutomation(body);

    expect(JSON.parse(fetchMock.mock.calls[0][1].body as string)).toEqual(body);
  });
});

describe("updateAutomation", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse({ ...stubAutomation, enabled: false }));
  });

  it("issues PATCH /api/automations/{id} with the body", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.updateAutomation("auto-1", { enabled: false });

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/auto-1");
    expect((init.method as string).toUpperCase()).toBe("PATCH");
    expect(JSON.parse(init.body as string)).toEqual({ enabled: false });
  });
});

describe("deleteAutomation", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
  });

  it("issues DELETE /api/automations/{id}", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.deleteAutomation("auto-1");

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/auto-1");
    expect((init.method as string).toUpperCase()).toBe("DELETE");
  });
});

describe("runAutomation", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi
      .fn()
      .mockResolvedValue(jsonResponse({ automation_id: "auto-1", status: "started" }, 202));
  });

  it("issues POST /api/automations/{id}/run with no body", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.runAutomation("auto-1");

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/auto-1/run");
    expect((init.method as string).toUpperCase()).toBe("POST");
    expect(init.body).toBeUndefined();
  });

  it("returns the 202 response body", async () => {
    const client = createClient(makeConfig(fetchMock));
    const result = await client.runAutomation("auto-1");
    expect(result).toEqual({ automation_id: "auto-1", status: "started" });
  });

  it("propagates a 409 (already running) as an ApiError", async () => {
    fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ detail: "This automation is already running." }), {
        status: 409,
        headers: { "Content-Type": "application/json" },
      })
    );
    const client = createClient(makeConfig(fetchMock));

    await expect(client.runAutomation("auto-1")).rejects.toMatchObject({
      status: 409,
      detail: "This automation is already running.",
    });
  });
});

describe("resumeAutomation", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        ...stubAutomation,
        status: "active",
        last_error: null,
        steps: stubAutomation.steps.map((s) =>
          s.role === "trigger" ? { ...s, next_run_at: "2026-07-14T08:00:00Z" } : s
        ),
      })
    );
  });

  it("issues POST /api/automations/{id}/resume with no body", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.resumeAutomation("auto-1");

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/auto-1/resume");
    expect((init.method as string).toUpperCase()).toBe("POST");
    expect(init.body).toBeUndefined();
  });

  it("returns the resumed AutomationOut (status active, schedule restored, error cleared)", async () => {
    const client = createClient(makeConfig(fetchMock));
    const result = await client.resumeAutomation("auto-1");
    expect(result.status).toBe("active");
    expect(result.last_error).toBeNull();
    const triggerStep = result.steps.find((s) => s.role === "trigger");
    expect(triggerStep?.next_run_at).not.toBeNull();
  });

  it("propagates a 409 (not in error state) as an ApiError", async () => {
    fetchMock = vi
      .fn()
      .mockResolvedValue(
        new Response(
          JSON.stringify({ detail: "Automation is not in an error state — nothing to resume." }),
          { status: 409, headers: { "Content-Type": "application/json" } }
        )
      );
    const client = createClient(makeConfig(fetchMock));

    await expect(client.resumeAutomation("auto-1")).rejects.toMatchObject({
      status: 409,
    });
  });
});

describe("getAutomation", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubAutomation));
  });

  it("issues GET /api/automations/{id}", async () => {
    const client = createClient(makeConfig(fetchMock));
    await client.getAutomation("auto-1");

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/auto-1");
    expect((init.method as string).toUpperCase()).toBe("GET");
  });
});

// The composer's single write chokepoint (the PUT
// /{id}/graph, wired to the client here).
describe("saveAutomationGraph", () => {
  const graphBody = {
    steps: [
      {
        id: "step-1",
        block_id: "block-1",
        role: "trigger",
        position: 0,
        params: {},
        output_key: null,
        container_step_id: null,
      },
    ],
    edges: [],
    paths: [],
    version: "2026-08-01T00:00:00Z",
  };

  it("issues PUT /api/automations/{id}/graph with the body", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubAutomation));
    const client = createClient(makeConfig(fetchMock));

    await client.saveAutomationGraph("auto-1", graphBody);

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/automations/auto-1/graph");
    expect((init.method as string).toUpperCase()).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual(graphBody);
  });

  it("returns the saved AutomationOut", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubAutomation));
    const client = createClient(makeConfig(fetchMock));

    const result = await client.saveAutomationGraph("auto-1", graphBody);
    expect(result).toEqual(stubAutomation);
  });

  it("on 422, throws AutomationGraphValidationError carrying the structured issues (not a generic string-detail ApiError)", async () => {
    const issues = [
      { code: "no_trigger_step", message: "This automation has no trigger.", step_id: null },
    ];
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ detail: issues }, 422));
    const client = createClient(makeConfig(fetchMock));

    const error = await client.saveAutomationGraph("auto-1", graphBody).catch((e) => e);
    expect(error).toBeInstanceOf(AutomationGraphValidationError);
    expect((error as AutomationGraphValidationError).issues).toEqual(issues);
  });

  it("on 409, propagates a plain ApiError (optimistic-concurrency conflict)", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        jsonResponse(
          { detail: "This automation changed since it was last loaded — reload and retry." },
          409
        )
      );
    const client = createClient(makeConfig(fetchMock));

    await expect(client.saveAutomationGraph("auto-1", graphBody)).rejects.toMatchObject({
      status: 409,
    });
  });
});

describe("step tool approvals", () => {
  it("GETs and PUTs /api/automations/{id}/steps/{step}/tool-approvals", async () => {
    const fetchMock = vi
      .fn()
      .mockImplementation(() =>
        Promise.resolve(jsonResponse({ step_id: "s-1", tools: [], webhook_triggered: true }))
      );
    const client = createClient(makeConfig(fetchMock));
    const got = await client.getAutomationStepToolApprovals("auto-1", "s-1");
    expect(got.webhook_triggered).toBe(true);
    const [getUrl, getInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(getUrl).toBe("http://localhost:8000/api/automations/auto-1/steps/s-1/tool-approvals");
    expect(getInit.method).toBe("GET");

    await client.setAutomationStepToolApprovals("auto-1", "s-1", {
      tools: [{ mcp_server_id: "srv-1", mcp_tool: "send" }],
    });
    const [putUrl, putInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(putUrl).toBe("http://localhost:8000/api/automations/auto-1/steps/s-1/tool-approvals");
    expect(putInit.method).toBe("PUT");
    expect(JSON.parse(putInit.body as string)).toEqual({
      tools: [{ mcp_server_id: "srv-1", mcp_tool: "send" }],
    });
  });

  it("PUTs a tool's own Ask before running", async () => {
    const fetchMock = vi
      .fn()
      .mockImplementation(() =>
        Promise.resolve(
          jsonResponse({ mcp_server_id: "srv-1", tool: "a/b", previous: "default", mode: "ask" })
        )
      );
    const client = createClient(makeConfig(fetchMock));
    await client.admin.setToolAskMode("srv-1", "a/b", "ask");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/tools/mcp-servers/srv-1/tools/a%2Fb/ask");
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({ mode: "ask" });
  });
});

describe("previewSchedule", () => {
  it("POSTs the cron and timezone and returns the backend's preview", async () => {
    const preview = {
      valid: true,
      error: null,
      summary: "Mondays at 09:00 (Europe/Berlin)",
      next_runs: ["2026-11-23T08:00:00Z"],
    };
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(preview));
    const client = createClient(makeConfig(fetchMock));

    const result = await client.previewSchedule({ cron: "0 9 * * 1", timezone: "Europe/Berlin" });

    expect(result).toEqual(preview);
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toBe("http://localhost:8000/api/automations/schedule/preview");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ cron: "0 9 * * 1", timezone: "Europe/Berlin" });
  });
});
