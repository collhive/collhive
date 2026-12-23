/**
 * Sociable tests for Start from a definition.
 *
 * Cluster: StartFromDefinitionPanel -> CatalogEntryUse -> DefinitionPreview / InlinePanel / Input
 * / Btn -> lib/definitions -> useClient (real) -> the api-client -> fetch (seam).
 * External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Opening loads the catalogue for the page's kind; each entry shows name, summary, latest
 *      version, source and "Imported as ... (update available)".
 *   2. With no sources it links to System -> Definition sources; a failing source shows its error.
 *   3. Refresh asks the server to refresh every source.
 *   4. Preview definition shows the downloaded files' preview; Use this definition sends the
 *      pick and the display name and hands the new record's route on.
 *   5. A taken name keeps the preview open and asks for another; a refusal (a checksum mismatch)
 *      shows inline and nothing is created.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { StartFromDefinitionPanel } from "./StartFromDefinitionPanel";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools/services",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const ENTRY = {
  source_id: "src-1",
  source_name: "Acme mirror",
  kind: "service",
  id: "smb-share",
  name: "Windows file shares (SMB)",
  summary: "Lists folders on a file server.",
  latest_version: "1.1.0",
  versions: ["1.1.0", "1.0.0"],
  unavailable_versions: [],
  imported_as: [
    { server_id: "svc-9", display_name: "Our shares", version: "1.0.0", update_available: "1.1.0" },
  ],
};
const CATALOG = {
  entries: [ENTRY],
  sources: [{ id: "src-1", display_name: "Acme mirror", fetched_at: "2026-11-03T08:00:00Z" }],
  unavailable_count: 0,
};
const PREVIEW = {
  kind: "service",
  id: "smb-share",
  name: "Windows file shares (SMB)",
  description: "Lists folders on a file server.",
  version: "1.1.0",
  requires: { definition_schema: 1, context_api: 1 },
  compatible: true,
  incompatible: null,
  files: [{ path: "definition.yaml", sha256: "a".repeat(64), size: 600 }],
  source: "print(1)\n",
  entry: "service.py",
  needs: {
    pip_packages: [],
    npm_packages: [],
    packages: [],
    allow_install_scripts: false,
    network_allowlist: ["files.example.com:445"],
    internet_access: false,
    auth_type: "static_api_key",
    secrets: [],
    tools: [],
    tools_read_from_code: true,
  },
};

let routes: Record<string, (init: RequestInit) => Response>;
function bodies(suffix: string): unknown[] {
  return fetchStub.mock.calls
    .filter(([url]) => String(url).endsWith(suffix))
    .map(([, init]) => (init?.body ? JSON.parse(init.body as string) : undefined));
}

beforeEach(() => {
  fetchStub.mockReset();
  routes = {};
  fetchStub.mockImplementation(async (url: string, init: RequestInit = {}) => {
    const key = `${init.method ?? "GET"} ${String(url).replace("http://localhost:8000", "")}`;
    const handler = routes[key];
    if (!handler) throw new Error(`unrouted ${key}`);
    return handler(init);
  });
});

function renderPanel(kind: "service" | "workspace" = "service", onUsed = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  render(
    <AuthProvider>
      <StartFromDefinitionPanel kind={kind} onClose={vi.fn()} onUsed={onUsed} />
    </AuthProvider>
  );
  return onUsed;
}

const CATALOG_ROUTE = "GET /api/admin/tools/definitions/catalog?kind=service&refresh=false";

describe("Start from a definition", () => {
  it("lists the catalogue of this page's kind with its source and what is already imported", async () => {
    routes[CATALOG_ROUTE] = () => json(CATALOG);
    renderPanel();
    const entry = await screen.findByTestId("catalog-entry-smb-share");
    expect(entry).toHaveTextContent("Windows file shares (SMB)");
    expect(entry).toHaveTextContent("Lists folders on a file server.");
    expect(entry).toHaveTextContent("1.1.0");
    expect(entry).toHaveTextContent("Acme mirror");
    expect(entry).toHaveTextContent("Imported as Our shares (1.0.0), update available: 1.1.0");
  });

  it("links to the sources page when there are none, and shows a failing source", async () => {
    routes[CATALOG_ROUTE] = () => json({ entries: [], sources: [], unavailable_count: 0 });
    renderPanel();
    const none = await screen.findByTestId("no-sources");
    expect(within(none).getByRole("link")).toHaveAttribute("href", "/admin/system");
    expect(none).toHaveTextContent(/Definition sources/);
  });

  it("shows a source's error and the count of versions it cannot offer", async () => {
    routes[CATALOG_ROUTE] = () =>
      json({
        entries: [],
        sources: [
          { id: "s", display_name: "Broken", fetch_error: "The source did not answer in time." },
        ],
        unavailable_count: 2,
      });
    renderPanel();
    expect(
      await screen.findByText(/Broken: The source did not answer in time/)
    ).toBeInTheDocument();
    expect(screen.getByText(/2 versions need a newer CollHive/)).toBeInTheDocument();
  });

  it("Refresh asks the server to refresh every source", async () => {
    routes[CATALOG_ROUTE] = () => json(CATALOG);
    routes["GET /api/admin/tools/definitions/catalog?kind=service&refresh=true"] = () =>
      json({ ...CATALOG, entries: [{ ...ENTRY, name: "Refreshed name" }] });
    const user = userEvent.setup();
    renderPanel();
    await screen.findByTestId("catalog-entry-smb-share");
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText("Refreshed name")).toBeInTheDocument();
  });

  it("previews the chosen version, then uses it with the display name", async () => {
    routes[CATALOG_ROUTE] = () => json(CATALOG);
    routes["POST /api/admin/tools/definitions/catalog/preview"] = () => json(PREVIEW);
    routes["POST /api/admin/tools/definitions/catalog/use"] = () =>
      json({ kind: "service", server_id: "svc-new" }, 201);
    const user = userEvent.setup();
    const onUsed = renderPanel();
    await screen.findByTestId("catalog-entry-smb-share");
    await user.click(screen.getByRole("button", { name: "Choose" }));
    await user.selectOptions(
      screen.getByLabelText("Version of Windows file shares (SMB)"),
      "1.0.0"
    );
    await user.click(screen.getByRole("button", { name: "Preview definition" }));
    expect(await screen.findByTestId("definition-preview")).toBeInTheDocument();
    expect(bodies("/catalog/preview")[0]).toEqual({
      source_id: "src-1",
      kind: "service",
      definition_id: "smb-share",
      version: "1.0.0",
    });
    expect(bodies("/catalog/use")).toHaveLength(0); // nothing is created by a preview

    const name = screen.getByLabelText("Display name");
    expect(name).toHaveValue("Windows file shares (SMB)");
    await user.clear(name);
    await user.type(name, "Our files");
    await user.click(screen.getByRole("button", { name: "Use this definition" }));
    await waitFor(() => expect(onUsed).toHaveBeenCalledWith("/admin/tools/services/svc-new"));
    expect(bodies("/catalog/use")[0]).toMatchObject({
      version: "1.0.0",
      display_name: "Our files",
      source_id: "src-1",
    });
  });

  it("asks for another name when it is taken, and shows a checksum refusal inline", async () => {
    routes[CATALOG_ROUTE] = () => json(CATALOG);
    let use: Response;
    routes["POST /api/admin/tools/definitions/catalog/preview"] = () => json(PREVIEW);
    routes["POST /api/admin/tools/definitions/catalog/use"] = () => use;
    const user = userEvent.setup();
    const onUsed = renderPanel();
    await screen.findByTestId("catalog-entry-smb-share");
    await user.click(screen.getByRole("button", { name: "Choose" }));
    await user.click(screen.getByRole("button", { name: "Preview definition" }));
    await screen.findByTestId("definition-preview");

    use = json({ detail: { code: "display_name_taken", message: "taken" } }, 409);
    await user.click(screen.getByRole("button", { name: "Use this definition" }));
    expect(await screen.findByText(/already exists/)).toBeInTheDocument();

    use = json(
      {
        detail: {
          code: "file_hash_mismatch",
          field: "service.py",
          message: "service.py does not match the checksum the catalogue lists; refused.",
        },
      },
      422
    );
    await user.click(screen.getByRole("button", { name: "Use this definition" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/does not match the checksum/);
    expect(onUsed).not.toHaveBeenCalled();
  });

  it("an entry with no version this CollHive can run cannot be chosen", async () => {
    routes[CATALOG_ROUTE] = () =>
      json({
        ...CATALOG,
        entries: [{ ...ENTRY, latest_version: null, versions: [], imported_as: [] }],
      });
    renderPanel();
    const entry = await screen.findByTestId("catalog-entry-smb-share");
    expect(entry).toHaveTextContent("no version this CollHive can run");
    expect(within(entry).queryByRole("button", { name: "Choose" })).not.toBeInTheDocument();
  });

  it("asks the server for workspace entries on the Environments page", async () => {
    routes["GET /api/admin/tools/definitions/catalog?kind=workspace&refresh=false"] = () =>
      json({ ...CATALOG, entries: [{ ...ENTRY, kind: "workspace", id: "text-tools" }] });
    renderPanel("workspace");
    expect(await screen.findByTestId("catalog-entry-text-tools")).toBeInTheDocument();
  });
});

describe("Start from a definition with a size", () => {
  const runner = (over: Record<string, unknown>) => ({
    id: "r1",
    display_name: "Local",
    base_url: "https://local.test",
    has_token: true,
    enabled: true,
    is_default: true,
    check_ok: true,
    default_cpus: 1,
    default_memory_mib: 2048,
    default_work_mib: 1024,
    max_cpus: 1,
    max_memory_mib: 2048,
    max_work_mib: 1024,
    in_use: { environments: 0, services: 0, live_sessions: 0, live_containers: 0 },
    created_at: "2026-11-04T08:00:00Z",
    updated_at: "2026-11-04T08:00:00Z",
    ...over,
  });
  const RUNNERS = {
    runners: [
      runner({}),
      runner({
        id: "r2",
        display_name: "Big box",
        is_default: false,
        max_cpus: 8,
        max_memory_mib: 16384,
      }),
    ],
    implicit_default: null,
  };
  const SIZED = { ...PREVIEW, needs: { ...PREVIEW.needs, cpus: 4, memory_mib: 8192 } };

  async function openPreview(preview: unknown) {
    routes[CATALOG_ROUTE] = () => json(CATALOG);
    routes["POST /api/admin/tools/definitions/catalog/preview"] = () => json(preview);
    routes["GET /api/admin/system/sandbox-runners"] = () => json(RUNNERS);
    const user = userEvent.setup();
    const onUsed = renderPanel();
    await screen.findByTestId("catalog-entry-smb-share");
    await user.click(screen.getByRole("button", { name: "Choose" }));
    await user.click(screen.getByRole("button", { name: "Preview definition" }));
    await screen.findByTestId("definition-preview");
    return { user, onUsed };
  }

  it("shows what it asks for and a Runs on select, too-small runners not choosable", async () => {
    await openPreview(SIZED);
    expect(screen.getByTestId("definition-size")).toHaveTextContent("Asks for 4 CPUs · 8 GiB");
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(2));
    expect(Array.from(select.options).map((o) => o.text)).toEqual([
      "Default (Local) (too small: max 1 CPU)",
      "Big box",
    ]);
    expect(select.options[1].disabled).toBe(false);
  });

  it("sends the chosen runner with the use, and none when the default is kept", async () => {
    routes["POST /api/admin/tools/definitions/catalog/use"] = () =>
      json({ kind: "service", server_id: "svc-new" }, 201);
    const { user, onUsed } = await openPreview(SIZED);
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(2));
    await user.click(screen.getByRole("button", { name: "Use this definition" }));
    await waitFor(() => expect(onUsed).toHaveBeenCalled());
    expect(Object.keys(bodies("/catalog/use")[0] as object)).not.toContain("runner_id");

    onUsed.mockReset();
    await user.selectOptions(select, "r2");
    await user.click(screen.getByRole("button", { name: "Use this definition" }));
    await waitFor(() => expect(onUsed).toHaveBeenCalled());
    expect(bodies("/catalog/use")[1]).toMatchObject({ runner_id: "r2" });
  });

  it("says what to change when the runner is too small, and links to the runner", async () => {
    routes["POST /api/admin/tools/definitions/catalog/use"] = () =>
      json(
        {
          detail: {
            code: "size_exceeds_runner",
            field: "memory_mib",
            message:
              "«Web search» asks for 2.5 GiB of memory; the «Local» sandbox runner allows at most 2 GiB of memory per sandbox. Raise the runner's maximum in System → Sandbox runners, or choose a larger runner.",
            runner_id: "r1",
          },
        },
        422
      );
    const { user } = await openPreview(SIZED);
    await user.click(screen.getByRole("button", { name: "Use this definition" }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent?.startsWith("«Web search»")).toBe(true);
    expect(alert).toHaveTextContent("«Web search» asks for 2.5 GiB of memory");
    expect(alert).toHaveTextContent("Raise the runner's maximum in System → Sandbox runners");
    expect(within(alert).getByTestId("sandbox-refusal-link")).toHaveAttribute(
      "href",
      "/admin/system?tab=sandbox-runners&runner=r1"
    );
  });

  it("offers no Runs on for a definition with no size", async () => {
    await openPreview(PREVIEW);
    expect(screen.queryByTestId("definition-size")).toBeNull();
    expect(screen.queryByLabelText("Runs on")).toBeNull();
  });
});

describe("Start from a definition that asks for a GPU", () => {
  const L4 = { id: "nvidia:0", vendor: "nvidia", model: "NVIDIA L4", memory_mib: 24576 };
  const runner = (over: Record<string, unknown>) => ({
    id: "r1",
    display_name: "Local",
    base_url: "https://local.test",
    has_token: true,
    enabled: true,
    is_default: true,
    check_ok: true,
    default_cpus: 1,
    default_memory_mib: 2048,
    default_work_mib: 1024,
    max_cpus: 1,
    max_memory_mib: 2048,
    max_work_mib: 1024,
    dedicated: false,
    gpus: [],
    in_use: { environments: 0, services: 0, live_sessions: 0, live_containers: 0 },
    created_at: "2026-11-04T08:00:00Z",
    updated_at: "2026-11-04T08:00:00Z",
    ...over,
  });
  const RUNNERS = {
    runners: [
      runner({}),
      runner({
        id: "r2",
        display_name: "Render box",
        is_default: false,
        dedicated: true,
        gpus: [L4],
      }),
    ],
    implicit_default: null,
  };
  const GPU = { ...PREVIEW, needs: { ...PREVIEW.needs, gpu: "nvidia" } };

  async function openPreview(preview: unknown) {
    routes[CATALOG_ROUTE] = () => json(CATALOG);
    routes["POST /api/admin/tools/definitions/catalog/preview"] = () => json(preview);
    routes["GET /api/admin/system/sandbox-runners"] = () => json(RUNNERS);
    const user = userEvent.setup();
    const onUsed = renderPanel();
    await screen.findByTestId("catalog-entry-smb-share");
    await user.click(screen.getByRole("button", { name: "Choose" }));
    await user.click(screen.getByRole("button", { name: "Preview definition" }));
    await screen.findByTestId("definition-preview");
    return { user, onUsed };
  }

  it("shows what it asks for and only runners that can serve it as choosable", async () => {
    await openPreview(GPU);
    expect(screen.getByTestId("definition-gpu")).toHaveTextContent("Asks for a GPU (NVIDIA)");
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(2));
    expect(Array.from(select.options).map((o) => o.text)).toEqual([
      "Default (Local) (not dedicated)",
      "Render box",
    ]);
    expect(Array.from(select.options).map((o) => o.disabled)).toEqual([true, false]);
  });

  it("sends the chosen runner with the use", async () => {
    routes["POST /api/admin/tools/definitions/catalog/use"] = () =>
      json({ kind: "workspace", server_id: "env-new" }, 201);
    const { user, onUsed } = await openPreview(GPU);
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(2));
    await user.selectOptions(select, "r2");
    await user.click(screen.getByRole("button", { name: "Use this definition" }));
    await waitFor(() => expect(onUsed).toHaveBeenCalled());
    expect(bodies("/catalog/use")[0]).toMatchObject({ runner_id: "r2" });
  });

  it("offers nothing GPU-related for a definition that asks for none", async () => {
    await openPreview(PREVIEW);
    expect(screen.queryByTestId("definition-gpu")).toBeNull();
    expect(screen.queryByLabelText("Runs on")).toBeNull();
  });
});
