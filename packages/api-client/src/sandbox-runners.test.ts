/**
 * Sandbox runner wrappers.
 *
 * External seam mocked: fetch. Everything else is real: makeHttp, createClient, URL, query and
 * body building, and the ApiError a refusal carries.
 */
import { describe, expect, it, vi } from "vitest";
import { createClient } from "./index";

function setup(status = 200, body: unknown = {}) {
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

const RUNNERS = "http://localhost:8000/api/admin/system/sandbox-runners";

describe("sandbox runner wrappers", () => {
  it("lists, creates and patches on the right routes", async () => {
    const list = setup(200, { runners: [] });
    await list.client.admin.listSandboxRunners();
    expect(list.call()).toMatchObject({ url: RUNNERS, method: "GET" });

    const create = setup(201, {});
    await create.client.admin.createSandboxRunner({ display_name: "A", base_url: "https://r/" });
    expect(create.call()).toMatchObject({
      url: RUNNERS,
      method: "POST",
      body: { display_name: "A", base_url: "https://r/" },
    });

    const patch = setup(200, {});
    await patch.client.admin.updateSandboxRunner("r1", { enabled: false, tls_ca: null });
    expect(patch.call()).toMatchObject({
      url: `${RUNNERS}/r1`,
      method: "PATCH",
      body: { enabled: false, tls_ca: null },
    });
  });

  it("deletes, with force only when asked", async () => {
    const plain = setup(204);
    await plain.client.admin.deleteSandboxRunner("r1");
    expect(plain.call()).toMatchObject({ url: `${RUNNERS}/r1`, method: "DELETE" });
    const forced = setup(204);
    await forced.client.admin.deleteSandboxRunner("r1", { force: true });
    expect(forced.call()).toMatchObject({ url: `${RUNNERS}/r1?force=true`, method: "DELETE" });
  });

  it("sets and clears the token, checks and makes default on their own routes", async () => {
    const set = setup(200, {});
    await set.client.admin.setSandboxRunnerToken("r1", "tok-1");
    expect(set.call()).toMatchObject({
      url: `${RUNNERS}/r1/token`,
      method: "PUT",
      body: { token: "tok-1" },
    });
    const clear = setup(200, {});
    await clear.client.admin.clearSandboxRunnerToken("r1");
    expect(clear.call()).toMatchObject({ url: `${RUNNERS}/r1/token`, method: "DELETE" });
    const check = setup(200, {});
    await check.client.admin.checkSandboxRunner("r1");
    expect(check.call()).toMatchObject({ url: `${RUNNERS}/r1/check`, method: "POST" });
    const def = setup(200, {});
    await def.client.admin.makeSandboxRunnerDefault("r1");
    expect(def.call()).toMatchObject({ url: `${RUNNERS}/r1/default`, method: "POST" });
  });

  it("keeps the 409 conflict detail on ApiError.detail", async () => {
    const detail = { code: "runner_in_use", message: "in use", records: [], can_force: false };
    const conflict = setup(409, { detail });
    await expect(conflict.client.admin.deleteSandboxRunner("r1")).rejects.toMatchObject({
      status: 409,
      detail,
    });
  });
});
