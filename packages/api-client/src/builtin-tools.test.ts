/**
 * Built-in tools wrappers — /api/admin/tools/built-in.
 *
 * External seam mocked: fetch. Everything else is real: makeHttp,
 * createClient, URL and body building, and the ApiError a 422 carries.
 */
import { describe, expect, it, vi } from "vitest";
import { ApiError, createClient } from "./index";

function setup(status = 200, body: unknown = {}) {
  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify(body), {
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

const BASE = "http://localhost:8000/api/admin/tools/built-in";

describe("built-in tools wrappers", () => {
  it("lists on GET /built-in", async () => {
    const s = setup(200, { tools: [] });
    await s.client.admin.getBuiltinTools();
    expect(s.call()).toEqual({ url: BASE, method: "GET", body: undefined });
  });

  it("writes a tool's whole settings object with PUT", async () => {
    const s = setup();
    await s.client.admin.updateBuiltinToolSettings("download_file", { max_file_mb: 40 });
    expect(s.call()).toEqual({
      url: `${BASE}/download_file/settings`,
      method: "PUT",
      body: { settings: { max_file_mb: 40 } },
    });
  });

  it("enables and disables the built-in server through the generic MCP-server routes", async () => {
    const on = setup();
    await on.client.admin.enableMcpServer("srv-1");
    expect(on.call()).toEqual({
      url: "http://localhost:8000/api/admin/tools/mcp-servers/srv-1/enable",
      method: "POST",
      body: undefined,
    });
    const off = setup();
    await off.client.admin.disableMcpServer("srv-1");
    expect(off.call().url).toBe("http://localhost:8000/api/admin/tools/mcp-servers/srv-1/disable");
  });

  it("surfaces a refused value as an ApiError carrying the server's text", async () => {
    const s = setup(422, { detail: "max_file_mb: Input should be greater than or equal to 1" });
    await expect(
      s.client.admin.updateBuiltinToolSettings("download_file", { max_file_mb: 0 })
    ).rejects.toSatisfy((e: unknown) => e instanceof ApiError && e.status === 422);
  });
});
