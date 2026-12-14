/**
 * Model-chain wrappers — /api/admin/model-chains.
 *
 * External seam mocked: fetch (outbound HTTP), routed by method + URL.
 * Everything else is real: makeHttp, createClient, URL and body building.
 */
import { describe, expect, it, vi } from "vitest";
import { createClient } from "./index";

const chain = {
  id: "c1",
  name: "EU only",
  members: [],
  created_at: "2026-10-06T00:00:00Z",
  updated_at: "2026-10-06T00:00:00Z",
};

function setup(status = 200, body: unknown = chain) {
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
  const call = (i = 0) => {
    const [url, init] = fetchMock.mock.calls[i] as unknown as [string, RequestInit];
    return {
      url,
      method: (init.method as string).toUpperCase(),
      body: init.body ? JSON.parse(init.body as string) : undefined,
    };
  };
  return { client, call };
}

describe("model chain wrappers", () => {
  it("lists, gets and creates", async () => {
    const { client, call } = setup(200, [chain]);
    await client.admin.listModelChains();
    expect(call()).toEqual({
      url: "http://localhost:8000/api/admin/model-chains",
      method: "GET",
      body: undefined,
    });

    const one = setup();
    await one.client.admin.getModelChain("c1");
    expect(one.call().url).toBe("http://localhost:8000/api/admin/model-chains/c1");

    const created = setup(201);
    await created.client.admin.createModelChain({ name: "EU only", model_ids: ["m1", "m2"] });
    expect(created.call()).toEqual({
      url: "http://localhost:8000/api/admin/model-chains",
      method: "POST",
      body: { name: "EU only", model_ids: ["m1", "m2"] },
    });
  });

  it("renames with PATCH and sets members with PUT, in the given order", async () => {
    const renamed = setup();
    await renamed.client.admin.renameModelChain("c1", "Europe");
    expect(renamed.call()).toEqual({
      url: "http://localhost:8000/api/admin/model-chains/c1",
      method: "PATCH",
      body: { name: "Europe" },
    });

    const members = setup();
    await members.client.admin.setModelChainMembers("c1", ["m2", "m1"]);
    expect(members.call()).toEqual({
      url: "http://localhost:8000/api/admin/model-chains/c1/members",
      method: "PUT",
      body: { model_ids: ["m2", "m1"] },
    });
  });

  it("deletes, and a 409 refusal carries the usages in detail", async () => {
    const ok = setup(204);
    await ok.client.admin.deleteModelChain("c1");
    expect(ok.call().method).toBe("DELETE");

    const usages = [{ kind: "persona", id: "p1", name: "Finance" }];
    const refused = setup(409, { detail: { usages } });
    await expect(refused.client.admin.deleteModelChain("c1")).rejects.toMatchObject({
      status: 409,
      detail: { usages },
    });
  });
});
