/**
 * Execution-environment wrappers — /api/admin/tools/environments.
 *
 * External seam mocked: fetch (outbound HTTP). Everything else is real:
 * makeHttp, createClient, URL and body building, and the ApiError a 422
 * carries (its object `detail` survives intact, so the admin form can place
 * the refusal by its `field`).
 */
import { describe, expect, it, vi } from "vitest";
import { ApiError, createClient } from "./index";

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

const BASE = "http://localhost:8000/api/admin/tools/environments";

describe("execution environment wrappers", () => {
  it("reads a workspace's blocked sites and patches its site list on the right routes", async () => {
    const blocked = setup(200, { list_set: true, sites: [] });
    await blocked.client.admin.getEnvironmentBlockedSites("e1");
    expect(blocked.call()).toEqual({
      url: `${BASE}/e1/blocked-sites`,
      method: "GET",
      body: undefined,
    });

    const patch = setup();
    await patch.client.admin.patchExecutionEnvironment("e1", {
      network_allowlist: ["portal.example.com"],
    });
    expect(patch.call().body).toEqual({ network_allowlist: ["portal.example.com"] });
    const remove = setup();
    await remove.client.admin.patchExecutionEnvironment("e1", { network_allowlist: null });
    expect(remove.call().body).toEqual({ network_allowlist: null });
  });

  it("lists, gets, creates, patches and deletes on the right routes", async () => {
    const list = setup(200, []);
    await list.client.admin.listExecutionEnvironments();
    expect(list.call()).toEqual({ url: BASE, method: "GET", body: undefined });

    const get = setup();
    await get.client.admin.getExecutionEnvironment("e1");
    expect(get.call()).toEqual({ url: `${BASE}/e1`, method: "GET", body: undefined });

    const create = setup(201);
    await create.client.admin.createExecutionEnvironment({ display_name: "Py" });
    expect(create.call()).toEqual({ url: BASE, method: "POST", body: { display_name: "Py" } });

    const patch = setup();
    await patch.client.admin.patchExecutionEnvironment("e1", { tools: [] });
    expect(patch.call()).toEqual({ url: `${BASE}/e1`, method: "PATCH", body: { tools: [] } });

    const del = setup(204);
    await del.client.admin.deleteExecutionEnvironment("e1");
    expect(del.call()).toEqual({ url: `${BASE}/e1`, method: "DELETE", body: undefined });
  });

  it("starts, lists and reads builds and tests on the right routes", async () => {
    const build = setup(202, { id: "b1", status: "queued" });
    const queued = await build.client.admin.buildExecutionEnvironment("e1");
    expect(build.call()).toEqual({ url: `${BASE}/e1/build`, method: "POST", body: undefined });
    expect(queued).toEqual({ id: "b1", status: "queued" });

    const builds = setup(200, []);
    await builds.client.admin.listExecutionEnvironmentBuilds("e1");
    expect(builds.call()).toEqual({ url: `${BASE}/e1/builds`, method: "GET", body: undefined });

    const oneBuild = setup();
    await oneBuild.client.admin.getExecutionEnvironmentBuild("e1", "b1");
    expect(oneBuild.call()).toEqual({
      url: `${BASE}/e1/builds/b1`,
      method: "GET",
      body: undefined,
    });

    const test = setup(202, { id: "t1", status: "queued" });
    const started = await test.client.admin.testExecutionEnvironment("e1");
    expect(test.call()).toEqual({ url: `${BASE}/e1/test`, method: "POST", body: undefined });
    expect(started).toEqual({ id: "t1", status: "queued" });

    const tests = setup(200, []);
    await tests.client.admin.listExecutionEnvironmentTests("e1");
    expect(tests.call()).toEqual({ url: `${BASE}/e1/tests`, method: "GET", body: undefined });

    const oneTest = setup();
    await oneTest.client.admin.getExecutionEnvironmentTest("e1", "t1");
    expect(oneTest.call()).toEqual({ url: `${BASE}/e1/tests/t1`, method: "GET", body: undefined });
  });

  it("lists the running sandboxes (optionally one environment's) and stops one", async () => {
    const all = setup(200, []);
    await all.client.admin.listEnvironmentSessions();
    expect(all.call()).toEqual({ url: `${BASE}/sessions`, method: "GET", body: undefined });

    const one = setup(200, []);
    await one.client.admin.listEnvironmentSessions({ environment_id: "e1" });
    expect(one.call()).toEqual({
      url: `${BASE}/sessions?environment_id=e1`,
      method: "GET",
      body: undefined,
    });

    const stop = setup(200, { id: "s1", stopped: true });
    const stopped = await stop.client.admin.stopEnvironmentSession("s1");
    expect(stop.call()).toEqual({
      url: `${BASE}/sessions/s1/stop`,
      method: "POST",
      body: undefined,
    });
    expect(stopped).toEqual({ id: "s1", stopped: true });
  });

  it("reads and restarts a sandbox's background processes", async () => {
    const read = setup(200, { id: "s1", daemons: [] });
    await read.client.admin.getEnvironmentSessionDaemons("s1");
    expect(read.call()).toEqual({
      url: `${BASE}/sessions/s1/daemons`,
      method: "GET",
      body: undefined,
    });

    const restart = setup(200, { id: "s1", daemons: [] });
    await restart.client.admin.restartEnvironmentSessionDaemons("s1");
    expect(restart.call()).toEqual({
      url: `${BASE}/sessions/s1/daemons/restart`,
      method: "POST",
      body: undefined,
    });
  });

  it("reads one sandbox and the recently ended page", async () => {
    const one = setup(200, { id: "s1" });
    await one.client.admin.getEnvironmentSession("s1");
    expect(one.call()).toEqual({ url: `${BASE}/sessions/s1`, method: "GET", body: undefined });

    const ended = setup(200, { items: [], total: 0, limit: 25, offset: 0, window_days: 7 });
    await ended.client.admin.listEndedEnvironmentSessions({ limit: 25, offset: 50 });
    expect(ended.call()).toEqual({
      url: `${BASE}/sessions/ended?limit=25&offset=50`,
      method: "GET",
      body: undefined,
    });

    const gone = setup(404, { detail: "Environment session not found" });
    const err = await gone.client.admin.getEnvironmentSession("x").catch((e: unknown) => e);
    expect((err as ApiError).status).toBe(404);
  });

  it("surfaces a 404 on a build of a missing environment as an ApiError", async () => {
    const { client } = setup(404, { detail: "Execution environment not found" });
    const err = await client.admin.buildExecutionEnvironment("gone").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(404);
  });

  it("keeps a structured 422 refusal's object detail on the ApiError", async () => {
    const refusal = { code: "package_name_invalid", field: "packages[1]", message: "bad" };
    const { client } = setup(422, { detail: refusal });
    const err = await client.admin
      .createExecutionEnvironment({ display_name: "Py" })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(422);
    expect((err as ApiError).detail).toEqual(refusal);
  });
});

describe("helper library wrappers", () => {
  it("lists, reads and deletes a helper on the right routes", async () => {
    const list = setup(200, []);
    await list.client.admin.listEnvironmentHelpers("e1");
    expect(list.call()).toEqual({ url: `${BASE}/e1/helpers`, method: "GET", body: undefined });

    const get = setup();
    await get.client.admin.getEnvironmentHelper("e1", "h1");
    expect(get.call()).toEqual({ url: `${BASE}/e1/helpers/h1`, method: "GET", body: undefined });

    const del = setup(204);
    await del.client.admin.deleteEnvironmentHelper("e1", "h1");
    expect(del.call()).toEqual({ url: `${BASE}/e1/helpers/h1`, method: "DELETE", body: undefined });
  });
});

describe("helper file wrappers", () => {
  it("uses the helper-files routes with each path segment encoded", async () => {
    const list = setup(200, {});
    await list.client.admin.listEnvironmentHelperFiles("e1");
    expect(list.call()).toEqual({ url: `${BASE}/e1/helper-files`, method: "GET", body: undefined });

    const put = setup(200, {});
    await put.client.admin.writeEnvironmentHelperFile("e1", "lib/a b.py", {
      content: "x",
      executable: false,
      rename_to: null,
    });
    expect(put.call()).toEqual({
      url: `${BASE}/e1/helper-files/lib/a%20b.py`,
      method: "PUT",
      body: { content: "x", executable: false, rename_to: null },
    });

    const del = setup(200, {});
    await del.client.admin.deleteServiceHelperFile("s1", "a.py");
    expect(del.call().url).toBe(
      "http://localhost:8000/api/admin/tools/services/s1/helper-files/a.py"
    );
    expect(del.call().method).toBe("DELETE");
  });

  it("creates a helper file with a POST on the collection route", async () => {
    const post = setup(201, {});
    await post.client.admin.createEnvironmentHelperFile("e1", {
      path: "a b.py",
      content: "x",
      executable: false,
    });
    expect(post.call()).toEqual({
      url: `${BASE}/e1/helper-files`,
      method: "POST",
      body: { path: "a b.py", content: "x", executable: false },
    });
    const svc = setup(201, {});
    await svc.client.admin.createServiceHelperFile("s1", { path: "a.py", content: "" });
    expect(svc.call().url).toBe("http://localhost:8000/api/admin/tools/services/s1/helper-files");
    expect(svc.call().method).toBe("POST");
  });
});
