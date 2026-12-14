/**
 * Definition sources, the catalogue and update from definition.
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

const SRC = "http://localhost:8000/api/admin/system/definition-sources";
const DEFS = "http://localhost:8000/api/admin/tools/definitions";
const TOOLS = "http://localhost:8000/api/admin/tools";

describe("definition source wrappers", () => {
  it("reads a source's cached definitions with a GET", async () => {
    const out = setup(200, { source_id: "s1", definitions: [] });
    await out.client.admin.getSourceDefinitions("s1");
    expect(out.call()).toMatchObject({ url: `${SRC}/s1/definitions`, method: "GET" });
  });

  it("lists, creates, patches, deletes and refreshes on the right routes", async () => {
    const list = setup(200, []);
    await list.client.admin.listDefinitionSources();
    expect(list.call()).toMatchObject({ url: SRC, method: "GET" });

    const create = setup(201, {});
    await create.client.admin.createDefinitionSource({ display_name: "A", base_url: "https://x/" });
    expect(create.call()).toMatchObject({
      url: SRC,
      method: "POST",
      body: { display_name: "A", base_url: "https://x/" },
    });

    const patch = setup(200, {});
    await patch.client.admin.updateDefinitionSource("s1", { enabled: false });
    expect(patch.call()).toMatchObject({
      url: `${SRC}/s1`,
      method: "PATCH",
      body: { enabled: false },
    });

    const del = setup(204);
    await del.client.admin.deleteDefinitionSource("s1");
    expect(del.call()).toMatchObject({ url: `${SRC}/s1`, method: "DELETE" });

    const refresh = setup(200, {});
    await refresh.client.admin.refreshDefinitionSource("s1");
    expect(refresh.call()).toMatchObject({ url: `${SRC}/s1/refresh`, method: "POST" });
  });

  it("sets and clears the token on its own route", async () => {
    const set = setup(200, {});
    await set.client.admin.setDefinitionSourceToken("s1", "tok-123");
    expect(set.call()).toMatchObject({
      url: `${SRC}/s1/token`,
      method: "PUT",
      body: { token: "tok-123" },
    });
    const clear = setup(200, {});
    await clear.client.admin.clearDefinitionSourceToken("s1");
    expect(clear.call()).toMatchObject({ url: `${SRC}/s1/token`, method: "DELETE" });
  });

  it("keeps the structured refusal and the taken-name 409 on ApiError.detail", async () => {
    const refusal = { code: "url_scheme", field: "base_url", message: "https only" };
    const refused = setup(422, { detail: refusal });
    await expect(
      refused.client.admin.createDefinitionSource({ display_name: "A", base_url: "http://x" })
    ).rejects.toMatchObject({ status: 422, detail: refusal });
    const taken = { code: "display_name_taken", message: "exists" };
    const conflict = setup(409, { detail: taken });
    await expect(
      conflict.client.admin.createDefinitionSource({ display_name: "A", base_url: "https://x" })
    ).rejects.toMatchObject({ status: 409, detail: taken });
  });
});

describe("catalogue wrappers", () => {
  it("reads the catalogue with the kind and refresh flags", async () => {
    const plain = setup(200, { entries: [], sources: [], unavailable_count: 0 });
    await plain.client.admin.getDefinitionCatalog();
    expect(plain.call().url).toBe(`${DEFS}/catalog`);
    const filtered = setup(200, {});
    await filtered.client.admin.getDefinitionCatalog({ kind: "service", refresh: true });
    expect(filtered.call().url).toBe(`${DEFS}/catalog?kind=service&refresh=true`);
  });

  it("previews and uses a catalogue pick", async () => {
    const pick = {
      source_id: "s1",
      kind: "service" as const,
      definition_id: "smb-share",
      version: "1.0.0",
    };
    const preview = setup(200, {});
    await preview.client.admin.previewCatalogDefinition(pick);
    expect(preview.call()).toMatchObject({
      url: `${DEFS}/catalog/preview`,
      method: "POST",
      body: pick,
    });
    const use = setup(201, { kind: "service", server_id: "x" });
    await use.client.admin.createFromCatalogDefinition({ ...pick, display_name: "Shares" });
    expect(use.call()).toMatchObject({
      url: `${DEFS}/catalog/use`,
      method: "POST",
      body: { ...pick, display_name: "Shares" },
    });
  });
});

describe("update from definition wrappers", () => {
  it("previews and applies a service update and its settings", async () => {
    const preview = setup(200, {});
    await preview.client.admin.previewServiceUpdate("s1");
    expect(preview.call().url).toBe(`${TOOLS}/services/s1/update-preview`);
    const versioned = setup(200, {});
    await versioned.client.admin.previewServiceUpdate("s1", "1.2.0");
    expect(versioned.call().url).toBe(`${TOOLS}/services/s1/update-preview?version=1.2.0`);

    const update = setup(200, {});
    await update.client.admin.updateServiceFromDefinition("s1", "1.2.0");
    expect(update.call()).toMatchObject({
      url: `${TOOLS}/services/s1/update`,
      method: "POST",
      body: { version: "1.2.0" },
    });
    const defaulted = setup(200, {});
    await defaulted.client.admin.updateServiceFromDefinition("s1");
    expect(defaulted.call().body).toEqual({});

    const settings = setup(200, {});
    await settings.client.admin.applyServiceUpdateSettings("s1", {
      version: "1.2.0",
      fields: ["auth"],
    });
    expect(settings.call()).toMatchObject({
      url: `${TOOLS}/services/s1/update/settings`,
      method: "POST",
      body: { version: "1.2.0", fields: ["auth"] },
    });
  });

  it("previews and applies a workspace update", async () => {
    const preview = setup(200, {});
    await preview.client.admin.previewEnvironmentUpdate("e1");
    expect(preview.call().url).toBe(`${TOOLS}/environments/e1/update-preview`);
    const update = setup(200, {});
    await update.client.admin.updateEnvironmentFromDefinition("e1");
    expect(update.call()).toMatchObject({
      url: `${TOOLS}/environments/e1/update`,
      method: "POST",
    });
  });
});
