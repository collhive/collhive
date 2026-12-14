/**
 * `admin.listProviderKinds` — GET /api/admin/providers/kinds.
 *
 * External seam mocked: fetch (outbound HTTP).
 * Everything else is real: makeHttp, createClient, URL construction.
 */
import { describe, expect, it, vi } from "vitest";
import { createClient } from "./index";

const kinds = [
  {
    kind: "anthropic",
    label: "Anthropic",
    default_base_url: "https://api.anthropic.com",
    base_url_required: false,
    base_url_help: "Host only",
    org_id_applies: false,
    discovery_available: true,
    discovery_path: "/v1/models",
    thinking_budget: "per_model",
    thinking_budget_unsupported_reason: null,
  },
];

describe("listProviderKinds", () => {
  it("GETs /api/admin/providers/kinds and returns the list", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify(kinds), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
    );
    const client = createClient({
      baseUrl: "http://localhost:8000",
      getToken: () => "tok",
      transport: { fetch: fetchMock },
    });

    const result = await client.admin.listProviderKinds();

    expect(result).toEqual(kinds);
    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("http://localhost:8000/api/admin/providers/kinds");
    expect((init.method as string).toUpperCase()).toBe("GET");
  });
});
