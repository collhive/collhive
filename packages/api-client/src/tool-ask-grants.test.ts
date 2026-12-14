/**
 * "Tools I'm not asked about" wrappers. fetch is the only mocked seam.
 */
import { describe, expect, it, vi } from "vitest";
import { createClient } from "./index";

function setup(body: unknown = [], status = 200) {
  const fetchMock = vi.fn(async () =>
    status === 204
      ? new Response(null, { status })
      : new Response(JSON.stringify(body), {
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
    return { url, method: (init.method as string).toUpperCase() };
  };
  return { client, call };
}

describe("tool ask grant wrappers", () => {
  it("lists the caller's grants", async () => {
    const { client, call } = setup([{ id: "g1", server_name: "Files", mcp_tool: "write_file" }]);
    expect(await client.listMyToolAskGrants()).toHaveLength(1);
    expect(call()).toEqual({ url: "http://localhost:8000/api/me/tool-ask-grants", method: "GET" });
  });

  it("revokes one grant", async () => {
    const { client, call } = setup(null, 204);
    await client.revokeMyToolAskGrant("g1");
    expect(call()).toEqual({
      url: "http://localhost:8000/api/me/tool-ask-grants/g1",
      method: "DELETE",
    });
  });

  it("revokes all grants", async () => {
    const { client, call } = setup(null, 204);
    await client.revokeAllMyToolAskGrants();
    expect(call()).toEqual({
      url: "http://localhost:8000/api/me/tool-ask-grants",
      method: "DELETE",
    });
  });

  it("lists and revokes a user's grants as an admin", async () => {
    const list = setup([{ id: "g1" }]);
    expect(await list.client.admin.listUserToolAskGrants("u1")).toHaveLength(1);
    expect(list.call()).toEqual({
      url: "http://localhost:8000/api/admin/users/u1/tool-ask-grants",
      method: "GET",
    });
    const del = setup(null, 204);
    await del.client.admin.revokeUserToolAskGrant("u1", "g1");
    expect(del.call()).toEqual({
      url: "http://localhost:8000/api/admin/users/u1/tool-ask-grants/g1",
      method: "DELETE",
    });
  });
});
