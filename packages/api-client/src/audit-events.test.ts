/** Audit events search wrapper: the query and the abort signal reach fetch. */
import { describe, expect, it, vi } from "vitest";
import { createClient } from "./index";

function setup() {
  const fetchMock = vi.fn(
    async () =>
      new Response(JSON.stringify({ items: [], next_cursor: null }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
  );
  const client = createClient({
    baseUrl: "http://localhost:8000",
    getToken: () => "tok",
    transport: { fetch: fetchMock },
  });
  return { client, fetchMock };
}

describe("listAuditEvents", () => {
  it("sends the filters as a query and passes the abort signal to fetch", async () => {
    const { client, fetchMock } = setup();
    const ctl = new AbortController();
    await client.admin.listAuditEvents(
      { q: "invoice", status: "error", from: "2026-10-01T00:00:00Z", limit: 100, cursor: "c" },
      { signal: ctl.signal }
    );
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    const u = new URL(url);
    expect(u.pathname).toBe("/api/admin/audit/events");
    expect(u.searchParams.get("q")).toBe("invoice");
    expect(u.searchParams.get("status")).toBe("error");
    expect(u.searchParams.get("cursor")).toBe("c");
    expect(init.signal).toBe(ctl.signal);
  });
});
