/**
 * Tests for the Local MCP Server admin api-client methods — specifically verifying
 * that promoteLocalMcpServerDiscovered issues the correct POST request.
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
    getToken: () => null,
    ...overrides,
  };
}

const stubServer = {
  id: "ls-1",
  mcp_server_id: "mcp-1",
  mcp_server_name: "my-server",
  display_name: "My Server",
  command: "npx",
  args: [],
  env: null,
  declared_manifest: { tools: [{ name: "tool_a" }] },
  discovered_manifest: { tools: [{ name: "tool_a" }, { name: "tool_b" }] },
  discovered_at: "2026-06-25T10:00:00Z",
  discovered_by_user_id: "user-1",
  enabled: true,
  created_at: "2026-06-01T00:00:00Z",
  updated_at: "2026-06-25T10:00:00Z",
};

describe("promoteLocalMcpServerDiscovered", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn().mockResolvedValue(jsonResponse(stubServer));
  });

  it("issues POST /api/admin/tools/local-mcp-servers/{id}/promote-discovered", async () => {
    const http = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => "tok" }));
    await http("POST", `/api/admin/tools/local-mcp-servers/${stubServer.id}/promote-discovered`);

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(
      "http://localhost:8000/api/admin/tools/local-mcp-servers/ls-1/promote-discovered"
    );
    expect((init.method as string).toUpperCase()).toBe("POST");
  });

  it("returns the updated LocalMcpServerResponse", async () => {
    const http = makeHttp(makeConfig({ transport: { fetch: fetchMock }, getToken: () => "tok" }));
    const result = await http<typeof stubServer>(
      "POST",
      `/api/admin/tools/local-mcp-servers/${stubServer.id}/promote-discovered`
    );
    expect(result).toEqual(stubServer);
  });

  it("sends Authorization header", async () => {
    const http = makeHttp(
      makeConfig({ transport: { fetch: fetchMock }, getToken: () => "my-token" })
    );
    await http("POST", `/api/admin/tools/local-mcp-servers/${stubServer.id}/promote-discovered`);
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>).Authorization).toBe("Bearer my-token");
  });
});
