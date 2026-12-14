/**
 * Usage wrappers: the conversation's usage, the per-user setting,
 * and the Users list's month sort. fetch is the only mocked seam.
 */
import { describe, expect, it, vi } from "vitest";
import { createClient } from "./index";

function setup(body: unknown = {}) {
  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify(body), {
        status: 200,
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

describe("usage wrappers", () => {
  it("reads a conversation's usage", async () => {
    const { client, call } = setup({ total_tokens: 3 });
    expect(await client.getConversationUsage("c1")).toEqual({ total_tokens: 3 });
    expect(call()).toEqual({
      url: "http://localhost:8000/api/conversations/c1/usage",
      method: "GET",
      body: undefined,
    });
  });

  it("sets a user's three usage boxes", async () => {
    const { client, call } = setup({});
    await client.admin.setUserUsageVisibility("u1", { model: true, tokens: false, cost: true });
    expect(call()).toEqual({
      url: "http://localhost:8000/api/admin/users/u1/usage-visibility",
      method: "PATCH",
      body: { model: true, tokens: false, cost: true },
    });
  });

  it("lists users by this month's cost", async () => {
    const { client, call } = setup({ items: [], total: 0 });
    await client.admin.listUsers({ sort: "month_cost", order: "desc" });
    expect(call().url).toBe("http://localhost:8000/api/admin/users?sort=month_cost&order=desc");
  });
});
