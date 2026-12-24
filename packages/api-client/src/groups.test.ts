/**
 * Admin groups wrappers — /api/admin/groups.
 *
 * External seam mocked: fetch. Everything else is real: makeHttp, createClient, URL and body
 * building.
 */
import { describe, expect, it, vi } from "vitest";
import { createClient } from "./index";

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

const BASE = "http://localhost:8000/api/admin/groups";

describe("group wrappers", () => {
  it("lists, gets, creates and renames", async () => {
    let s = setup(200, []);
    await s.client.admin.listGroups();
    expect(s.call()).toEqual({ url: BASE, method: "GET", body: undefined });
    s = setup();
    await s.client.admin.getGroup("g1");
    expect(s.call().url).toBe(`${BASE}/g1`);
    s = setup(201);
    await s.client.admin.createGroup({ name: "Finance" });
    expect(s.call()).toEqual({
      url: BASE,
      method: "POST",
      body: { name: "Finance" },
    });
    s = setup();
    await s.client.admin.renameGroup("g1", "Money");
    expect(s.call()).toEqual({
      url: `${BASE}/g1`,
      method: "PATCH",
      body: { name: "Money" },
    });
  });

  it("previews and deletes", async () => {
    let s = setup();
    await s.client.admin.getGroupDeletePreview("g1");
    expect(s.call()).toEqual({
      url: `${BASE}/g1/delete-preview`,
      method: "GET",
      body: undefined,
    });
    s = setup();
    await s.client.admin.deleteGroup("g1");
    expect(s.call()).toEqual({
      url: `${BASE}/g1`,
      method: "DELETE",
      body: undefined,
    });
  });

  it("adds and removes members, and lists candidates", async () => {
    let s = setup();
    await s.client.admin.addGroupMembers("g1", ["u1", "u2"]);
    expect(s.call()).toEqual({
      url: `${BASE}/g1/members`,
      method: "POST",
      body: { user_ids: ["u1", "u2"] },
    });
    s = setup();
    await s.client.admin.removeGroupMembers("g1", ["u1"]);
    expect(s.call()).toEqual({
      url: `${BASE}/g1/members/remove`,
      method: "POST",
      body: { user_ids: ["u1"] },
    });
    s = setup();
    await s.client.admin.removeGroupMember("g1", "u1");
    expect(s.call()).toEqual({
      url: `${BASE}/g1/members/u1`,
      method: "DELETE",
      body: undefined,
    });
    s = setup(200, []);
    await s.client.admin.listGroupMemberCandidates("g1", {
      search: "ann",
      limit: 20,
    });
    expect(s.call().url).toBe(`${BASE}/g1/member-candidates?search=ann&limit=20`);
  });

  it("adds and removes personas", async () => {
    let s = setup();
    await s.client.admin.addGroupPersonas("g1", ["p1"]);
    expect(s.call()).toEqual({
      url: `${BASE}/g1/personas`,
      method: "POST",
      body: { persona_ids: ["p1"] },
    });
    s = setup();
    await s.client.admin.removeGroupPersonas("g1", ["p1"]);
    expect(s.call().url).toBe(`${BASE}/g1/personas/remove`);
    s = setup();
    await s.client.admin.removeGroupPersona("g1", "p1");
    expect(s.call()).toEqual({
      url: `${BASE}/g1/personas/p1`,
      method: "DELETE",
      body: undefined,
    });
  });

  it("writes the settings and the precedence", async () => {
    let s = setup();
    await s.client.admin.setGroupSecurityProfile("g1", null);
    expect(s.call()).toEqual({
      url: `${BASE}/g1/security-profile`,
      method: "PUT",
      body: { security_profile_id: null },
    });
    s = setup(200, []);
    await s.client.admin.reorderGroups(["g2", "g1"]);
    expect(s.call()).toEqual({
      url: `${BASE}/precedence`,
      method: "PUT",
      body: { group_ids: ["g2", "g1"] },
    });
    s = setup();
    await s.client.admin.setGroupDebug("g1", true);
    expect(s.call()).toEqual({
      url: `${BASE}/g1/debug`,
      method: "PATCH",
      body: { debug_enabled: true },
    });
    s = setup();
    await s.client.admin.setGroupUsageVisibility("g1", {
      model: false,
      tokens: true,
      cost: true,
    });
    expect(s.call().url).toBe(`${BASE}/g1/usage-visibility`);
    expect(s.call().body).toEqual({ model: false, tokens: true, cost: true });
    s = setup();
    await s.client.admin.setGroupDetailLevel("g1", { detail_level: "plain" });
    expect(s.call()).toEqual({
      url: `${BASE}/g1/detail-level`,
      method: "PATCH",
      body: { detail_level: "plain" },
    });
    s = setup();
    await s.client.admin.setGroupDetailLevel("g1", { detail_level: null });
    expect(s.call().body).toEqual({ detail_level: null });
    s = setup();
    await s.client.admin.setUserDetailLevel("u1", { detail_level: "technical" });
    expect(s.call()).toEqual({
      url: "http://localhost:8000/api/admin/users/u1/detail-level",
      method: "PATCH",
      body: { detail_level: "technical" },
    });
    s = setup();
    await s.client.admin.setGroupAdminFlag("g1", true);
    expect(s.call()).toEqual({
      url: `${BASE}/g1/admin-flag`,
      method: "PATCH",
      body: { members_are_admins: true },
    });
  });
});
