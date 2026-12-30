/**
 * Definition settings wrappers - /api/admin/tools/{environments|services}/{id}/settings.
 * External seam mocked: fetch. Routes, methods and bodies are real; a secret goes in the body
 * of a PUT, never in the URL.
 */
import { describe, expect, it, vi } from "vitest";
import { createClient } from "./index";

function setup(status = 200, body: unknown = {}) {
  const fetchMock = vi.fn(
    async () =>
      new Response(status === 204 ? null : JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      })
  );
  const client = createClient({
    baseUrl: "http://localhost:8000",
    getToken: () => "tok",
    transport: { fetch: fetchMock },
  });
  const call = () => {
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    return {
      url,
      method: (init.method as string).toUpperCase(),
      body: init.body ? JSON.parse(init.body as string) : undefined,
    };
  };
  return { client, call };
}

const BASE = "http://localhost:8000/api/admin/tools";

describe("definition settings wrappers", () => {
  it("reads the settings of a workspace and of a service", async () => {
    const env = setup();
    await env.client.admin.getDefinitionSettings("environments", "e1");
    expect(env.call()).toMatchObject({ url: `${BASE}/environments/e1/settings`, method: "GET" });
    const svc = setup();
    await svc.client.admin.getDefinitionSettings("services", "s1");
    expect(svc.call().url).toBe(`${BASE}/services/s1/settings`);
  });

  it("patches values and dismissals", async () => {
    const { client, call } = setup();
    await client.admin.patchDefinitionSettings("services", "s1", {
      values: { RETRIES: 4, MODE: null },
      dismiss_notices: ["OLD"],
    });
    expect(call()).toEqual({
      url: `${BASE}/services/s1/settings`,
      method: "PATCH",
      body: { values: { RETRIES: 4, MODE: null }, dismiss_notices: ["OLD"] },
    });
  });

  it("sets a secret in the body and clears it by name", async () => {
    const set = setup(200, { name: "API_KEY", updated_at: "2026-12-29T00:00:00Z" });
    await set.client.admin.setDefinitionSecret("environments", "e1", "API_KEY", "s3cret-value");
    expect(set.call()).toEqual({
      url: `${BASE}/environments/e1/settings/secrets/API_KEY`,
      method: "PUT",
      body: { value: "s3cret-value" },
    });
    const clear = setup(204);
    await clear.client.admin.clearDefinitionSecret("environments", "e1", "API_KEY");
    expect(clear.call()).toMatchObject({
      url: `${BASE}/environments/e1/settings/secrets/API_KEY`,
      method: "DELETE",
    });
  });
});
