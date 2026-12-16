/**
 * Service wrappers - /api/admin/tools/services.
 *
 * External seam mocked: fetch. Everything else is real: makeHttp,
 * createClient, URL and body building, and the ApiError a 422 carries (its
 * object `detail` survives intact so the admin form can place the refusal).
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

const BASE = "http://localhost:8000/api/admin/tools/services";

describe("service wrappers", () => {
  it("lists, gets, creates, patches and deletes on the right routes", async () => {
    const list = setup(200, []);
    await list.client.admin.listServices();
    expect(list.call()).toEqual({ url: BASE, method: "GET", body: undefined });

    const get = setup();
    await get.client.admin.getService("s1");
    expect(get.call()).toEqual({ url: `${BASE}/s1`, method: "GET", body: undefined });

    const create = setup(201);
    await create.client.admin.createService({ display_name: "Py", runtime: "python" });
    expect(create.call()).toEqual({
      url: BASE,
      method: "POST",
      body: { display_name: "Py", runtime: "python" },
    });

    const patch = setup();
    await patch.client.admin.patchService("s1", { source: "x" });
    expect(patch.call()).toEqual({ url: `${BASE}/s1`, method: "PATCH", body: { source: "x" } });

    const del = setup(204);
    await del.client.admin.deleteService("s1");
    expect(del.call()).toEqual({ url: `${BASE}/s1`, method: "DELETE", body: undefined });
  });

  it("builds, lists builds and reads one build", async () => {
    const build = setup(202);
    await build.client.admin.buildService("s1");
    expect(build.call()).toEqual({ url: `${BASE}/s1/build`, method: "POST", body: undefined });

    const builds = setup(200, []);
    await builds.client.admin.listServiceBuilds("s1");
    expect(builds.call()).toEqual({ url: `${BASE}/s1/builds`, method: "GET", body: undefined });

    const one = setup();
    await one.client.admin.getServiceBuild("s1", "b1");
    expect(one.call()).toEqual({ url: `${BASE}/s1/builds/b1`, method: "GET", body: undefined });
  });

  it("lists, reads, requests and publishes revisions", async () => {
    const list = setup(200, []);
    await list.client.admin.listServiceRevisions("s1");
    expect(list.call()).toEqual({ url: `${BASE}/s1/revisions`, method: "GET", body: undefined });

    const one = setup();
    await one.client.admin.getServiceRevision("s1", "r1");
    expect(one.call()).toEqual({
      url: `${BASE}/s1/revisions/r1`,
      method: "GET",
      body: undefined,
    });

    const request = setup(202);
    await request.client.admin.requestServiceRevision("s1");
    expect(request.call()).toEqual({
      url: `${BASE}/s1/revisions`,
      method: "POST",
      body: undefined,
    });

    const publish = setup();
    await publish.client.admin.publishServiceRevision("s1", "r1");
    expect(publish.call()).toEqual({
      url: `${BASE}/s1/revisions/r1/publish`,
      method: "POST",
      body: undefined,
    });
  });

  it("sets and clears a secret by name, the value only in the body", async () => {
    const list = setup(200, { secrets: [], referenced: [], missing: [] });
    await list.client.admin.listServiceSecrets("s1");
    expect(list.call()).toEqual({ url: `${BASE}/s1/secrets`, method: "GET", body: undefined });

    const set = setup(200, { name: "API_KEY", is_set: true, updated_at: "2026-01-01T00:00:00Z" });
    await set.client.admin.setServiceSecret("s1", "API_KEY", "sekret");
    expect(set.call()).toEqual({
      url: `${BASE}/s1/secrets/API_KEY`,
      method: "PUT",
      body: { value: "sekret" },
    });

    const clear = setup(204);
    await clear.client.admin.clearServiceSecret("s1", "API_KEY");
    expect(clear.call()).toEqual({
      url: `${BASE}/s1/secrets/API_KEY`,
      method: "DELETE",
      body: undefined,
    });
  });

  it("tries a tool and lists and stops containers", async () => {
    const run = setup(200, { outcome: "ok", ok: true });
    await run.client.admin.tryService("s1", { tool: "t", arguments: { a: 1 }, revision_id: "r1" });
    expect(run.call()).toEqual({
      url: `${BASE}/s1/try`,
      method: "POST",
      body: { tool: "t", arguments: { a: 1 }, revision_id: "r1" },
    });

    const all = setup(200, []);
    await all.client.admin.listServiceContainers();
    expect(all.call()).toEqual({ url: `${BASE}/containers`, method: "GET", body: undefined });

    const one = setup(200, []);
    await one.client.admin.listServiceContainers("s1");
    expect(one.call()).toEqual({
      url: `${BASE}/containers?service_id=s1`,
      method: "GET",
      body: undefined,
    });

    const stop = setup(200, { id: "c1", service_id: "s1", stopped: true });
    await stop.client.admin.stopServiceContainer("c1");
    expect(stop.call()).toEqual({
      url: `${BASE}/containers/c1/stop`,
      method: "POST",
      body: undefined,
    });
  });

  it("deletes a service's stored data on its own route", async () => {
    const del = setup(200, { service_id: "s1", deleted: true, deleted_bytes: 10 });
    const result = await del.client.admin.deleteServiceStorage("s1");
    expect(del.call()).toEqual({
      url: `${BASE}/s1/storage/delete`,
      method: "POST",
      body: undefined,
    });
    expect(result.deleted).toBe(true);
  });

  it("lists and ends the kept-open sessions of a service", async () => {
    const list = setup(200, []);
    await list.client.admin.listServiceSessions("s1");
    expect(list.call()).toEqual({ url: `${BASE}/s1/sessions`, method: "GET", body: undefined });

    const end = setup(200, { ended: true });
    await end.client.admin.endServiceSession("s1", "abc123");
    expect(end.call()).toEqual({
      url: `${BASE}/s1/sessions/abc123`,
      method: "DELETE",
      body: undefined,
    });
  });

  it("reads a service's daemons and restarts them", async () => {
    const got = setup(200, { service_id: "s1", daemons: [] });
    await got.client.admin.getServiceDaemons("s1");
    expect(got.call()).toEqual({ url: `${BASE}/s1/daemons`, method: "GET", body: undefined });

    const restart = setup(200, { service_id: "s1", containers_ended: 1 });
    const result = await restart.client.admin.restartServiceDaemons("s1");
    expect(restart.call()).toEqual({
      url: `${BASE}/s1/daemons/restart`,
      method: "POST",
      body: undefined,
    });
    expect(result.containers_ended).toBe(1);
  });

  it("keeps a 422's object detail intact", async () => {
    const detail = {
      code: "network_allowlist_invalid",
      field: "network_allowlist[2]",
      message: "bad",
    };
    const { client } = setup(422, { detail });
    const err = await client.admin
      .patchService("s1", { network_allowlist: ["x"] })
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(422);
    expect((err as ApiError).detail).toEqual(detail);
  });
});

describe("definitions", () => {
  function raw(status = 200, body: BodyInit | null = "{}", headers: Record<string, string> = {}) {
    const fetchMock = vi.fn(async () => new Response(body, { status, headers }));
    const client = createClient({
      baseUrl: "http://localhost:8000",
      getToken: () => "tok",
      transport: { fetch: fetchMock },
    });
    const call = () => fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    return { client, call };
  }

  it("previews and imports a file as multipart, with the display name when given", async () => {
    const file = new Blob(["zip bytes"], { type: "application/zip" });
    const preview = raw(200, JSON.stringify({ kind: "service" }));
    await preview.client.admin.previewDefinition(file);
    const [previewUrl, previewInit] = preview.call();
    expect(previewUrl).toBe("http://localhost:8000/api/admin/tools/definitions/preview");
    expect(previewInit.method).toBe("POST");
    expect(previewInit.body).toBeInstanceOf(FormData);
    expect((previewInit.body as FormData).get("file")).toBeInstanceOf(Blob);
    expect((previewInit.headers as Record<string, string>)["Content-Type"]).toBeUndefined();

    const imported = raw(201, JSON.stringify({ kind: "service", server_id: "s9" }));
    const result = await imported.client.admin.importDefinition(file, "My copy");
    expect(result).toEqual({ kind: "service", server_id: "s9" });
    const [importUrl, importInit] = imported.call();
    expect(importUrl).toBe("http://localhost:8000/api/admin/tools/definitions/import");
    expect((importInit.body as FormData).get("display_name")).toBe("My copy");

    const unnamed = raw(201, JSON.stringify({ kind: "workspace", server_id: "e1" }));
    await unnamed.client.admin.importDefinition(file);
    expect((unnamed.call()[1].body as FormData).has("display_name")).toBe(false);
    expect((unnamed.call()[1].body as FormData).has("runner_id")).toBe(false);
  });

  it("imports onto a chosen runner, sending runner_id only when one is given", async () => {
    const file = new Blob(["zip bytes"], { type: "application/zip" });
    const onRunner = raw(201, JSON.stringify({ kind: "workspace", server_id: "e2" }));
    await onRunner.client.admin.importDefinition(file, "Copy", "runner-2");
    const form = onRunner.call()[1].body as FormData;
    expect(form.get("runner_id")).toBe("runner-2");
    expect(form.get("display_name")).toBe("Copy");
  });

  it("keeps the structured refusal and the taken-name 409 on ApiError.detail", async () => {
    const refusal = { code: "entry_file_missing", field: "entry", message: "needs service.py" };
    const refused = raw(422, JSON.stringify({ detail: refusal }));
    await expect(refused.client.admin.previewDefinition(new Blob(["x"]))).rejects.toMatchObject({
      status: 422,
      detail: refusal,
    });
    const taken = { code: "display_name_taken", message: "exists" };
    const conflict = raw(409, JSON.stringify({ detail: taken }));
    await expect(conflict.client.admin.importDefinition(new Blob(["x"]))).rejects.toMatchObject({
      status: 409,
      detail: taken,
    });
  });

  it("downloads an export with its query and the server's file name", async () => {
    const env = raw(200, "PK", {
      "Content-Type": "application/zip",
      "Content-Disposition": 'attachment; filename="my-tools-2.1.0.zip"',
    });
    const exported = await env.client.admin.exportEnvironmentDefinition("e1", {
      definition_id: "my-tools",
      version: "2.1.0",
    });
    expect(exported.filename).toBe("my-tools-2.1.0.zip");
    expect(await exported.blob.text()).toBe("PK");
    expect(env.call()[0]).toBe(
      "http://localhost:8000/api/admin/tools/environments/e1/export?definition_id=my-tools&version=2.1.0"
    );

    const svc = raw(200, "PK");
    const service = await svc.client.admin.exportServiceDefinition("s1", { revision_id: "r1" });
    expect(service.filename).toBeNull();
    expect(svc.call()[0]).toBe(
      "http://localhost:8000/api/admin/tools/services/s1/export?revision_id=r1"
    );
  });

  it("sets and lists a stdio MCP service's tool settings and reads its tools as the admin", async () => {
    const list = setup(200, []);
    await list.client.admin.listServiceToolSettings("s1");
    expect(list.call()).toEqual({
      url: `${BASE}/s1/tool-settings`,
      method: "GET",
      body: undefined,
    });

    const put = setup(200, {});
    await put.client.admin.setServiceToolSetting("s1", "create_issue", {
      enabled: false,
      read_only: null,
      destructive: true,
      description: null,
    });
    expect(put.call()).toEqual({
      url: `${BASE}/s1/tool-settings/create_issue`,
      method: "PUT",
      body: { enabled: false, read_only: null, destructive: true, description: null },
    });

    const read = setup(200, { outcome: "ok", tools: [] });
    await read.client.admin.readServiceToolsAsMe("s1");
    expect(read.call()).toEqual({
      url: `${BASE}/s1/read-tools`,
      method: "POST",
      body: undefined,
    });
    const readOne = setup(200, { outcome: "ok", tools: [] });
    await readOne.client.admin.readServiceToolsAsMe("s1", "r 1");
    expect(readOne.call().url).toBe(`${BASE}/s1/read-tools?revision_id=r+1`);
  });

  it("keeps the structured 422 of a refused tool setting", async () => {
    const { client } = setup(422, {
      detail: { code: "tool_flags_conflict", field: "read_only", message: "no" },
    });
    await expect(
      client.admin.setServiceToolSetting("s1", "x", {
        enabled: true,
        read_only: true,
        destructive: true,
      })
    ).rejects.toMatchObject({
      status: 422,
      detail: { code: "tool_flags_conflict" },
    });
    expect(ApiError).toBeDefined();
  });
});
