/**
 * `admin.rediscoverMcpServerOAuth` — POST
 * /api/admin/tools/mcp-servers/{id}/rediscover-oauth.
 *
 * External seam mocked: fetch (outbound HTTP).
 * Everything else is real: makeHttp, createClient, URL construction.
 */
import { describe, expect, it, vi } from "vitest";
import { createClient } from "./index";
import { ApiError } from "./types";

function client(fetchMock: ReturnType<typeof vi.fn>) {
  return createClient({
    baseUrl: "http://localhost:8000",
    getToken: () => "tok",
    transport: { fetch: fetchMock },
  });
}

describe("rediscoverMcpServerOAuth", () => {
  it("POSTs to the server's rediscover-oauth endpoint and returns the result", async () => {
    const result = {
      server: { id: "srv-1" },
      changes: [{ field: "token_url", old: "a", new: "b" }],
      client_registered: false,
      tokens_invalidated: true,
    };
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify(result), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
    );

    await expect(client(fetchMock).admin.rediscoverMcpServerOAuth("srv-1")).resolves.toEqual(
      result
    );
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/tools/mcp-servers/srv-1/rediscover-oauth");
    expect(init.method).toBe("POST");
  });

  it("surfaces the issuer-changed 422 as an ApiError carrying the server's detail", async () => {
    const detail =
      "the authorization server changed to https://evil.example.net — re-enter the Client ID and secret for it, or clear them to register";
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ detail }), {
        status: 422,
        headers: { "Content-Type": "application/json" },
      })
    );

    const error = await client(fetchMock)
      .admin.rediscoverMcpServerOAuth("srv-1")
      .catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(422);
    expect((error as ApiError).detail).toBe(detail);
  });
});
