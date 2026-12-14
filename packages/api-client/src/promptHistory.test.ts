/** The composer's prompt history wrapper. fetch is the only mocked seam. */
import { describe, expect, it, vi } from "vitest";
import { createClient } from "./index";

describe("getPromptHistory", () => {
  it("sends every persona id as a repeated query parameter, with q and limit", async () => {
    const fetchMock = vi.fn(
      async () =>
        new Response(JSON.stringify({ items: [], truncated: false }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
    );
    const client = createClient({
      baseUrl: "http://localhost:8000",
      getToken: () => "tok",
      transport: { fetch: fetchMock },
    });
    const out = await client.getPromptHistory({ personaIds: ["p1", "p2"], q: "dep loy", limit: 5 });
    expect(out).toEqual({ items: [], truncated: false });
    const [url] = fetchMock.mock.calls[0] as unknown as [string];
    const u = new URL(url);
    expect(u.pathname).toBe("/api/conversations/prompt-history");
    expect(u.searchParams.getAll("persona_ids")).toEqual(["p1", "p2"]);
    expect(u.searchParams.get("q")).toBe("dep loy");
    expect(u.searchParams.get("limit")).toBe("5");
  });
});
