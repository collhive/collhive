/**
 * Sociable tests for Import definition.
 *
 * Cluster: ImportDefinitionPanel -> InlinePanel / Input / Btn / DefinitionPreview ->
 * lib/definitions -> useClient (real) -> the api-client's multipart calls -> fetch (seam).
 * External seams mocked: fetch.
 *
 * Behaviour verified:
 *   1. Picking a file previews it: name, kind, version, what it needs, the files with
 *      their hashes and, for a service, its code read-only. Nothing is imported yet.
 *   2. The display name is prefilled with the definition's; Import sends the file and
 *      the name and hands the new record's route to the page (service or workspace).
 *   3. A taken name (409) keeps the panel open and asks for another, then imports.
 *   4. A refusal shows inline, naming the path into the definition; an incompatible
 *      definition cannot be imported.
 */
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { ImportDefinitionPanel } from "./ImportDefinitionPanel";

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

const API = "http://localhost:8000";

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const SERVICE_PREVIEW = {
  kind: "service",
  id: "smb-share",
  name: "Windows file shares (SMB)",
  description: "Lists folders on a file server.",
  version: "1.0.0",
  requires: { definition_schema: 1, context_api: 1 },
  compatible: true,
  incompatible: null,
  files: [
    { path: "definition.yaml", sha256: "a".repeat(64), size: 600 },
    { path: "service.py", sha256: "b".repeat(64), size: 2048 },
  ],
  source: "def main():\n    return 1\n",
  entry: "service.py",
  needs: {
    pip_packages: ["smbprotocol>=1.15,<2"],
    npm_packages: [],
    packages: [],
    allow_install_scripts: false,
    network_allowlist: ["files.example.com:445"],
    internet_access: false,
    auth_type: "static_api_key",
    secrets: ["SHARE_KEY"],
    tools: [],
    tools_read_from_code: true,
  },
};

const WORKSPACE_PREVIEW = {
  ...SERVICE_PREVIEW,
  kind: "workspace",
  id: "text-tools",
  name: "Text tools",
  requires: { definition_schema: 1 },
  files: [{ path: "definition.yaml", sha256: "c".repeat(64), size: 900 }],
  source: null,
  entry: null,
  needs: {
    ...SERVICE_PREVIEW.needs,
    network_allowlist: [],
    auth_type: null,
    secrets: [],
    tools: ["count_words"],
    tools_read_from_code: false,
  },
};

type Route = (body: FormData | undefined) => Response;

function serve(routes: Record<string, Route>) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const key = `${(init?.method ?? "GET").toUpperCase()} ${url.replace(API, "")}`;
    const route = routes[key];
    if (!route) return Promise.resolve(json({ detail: "unrouted" }, 404));
    return Promise.resolve(route(init?.body instanceof FormData ? init.body : undefined));
  });
}

const PREVIEW = "POST /api/admin/tools/definitions/preview";
const IMPORT = "POST /api/admin/tools/definitions/import";

function renderPanel(onImported = vi.fn(), onClose = vi.fn()) {
  localStorage.setItem("collhive_token", "test-token");
  render(
    <AuthProvider>
      <ImportDefinitionPanel onClose={onClose} onImported={onImported} />
    </AuthProvider>
  );
  return { onImported, onClose };
}

async function pick(name = "definition.zip") {
  const user = userEvent.setup();
  await user.upload(
    screen.getByLabelText("Definition file"),
    new File(["zip"], name, { type: "application/zip" })
  );
  return user;
}

beforeEach(() => {
  fetchStub.mockReset();
});

describe("Import definition", () => {
  it("previews a service file before importing anything", async () => {
    serve({ [PREVIEW]: () => json(SERVICE_PREVIEW) });
    renderPanel();
    await pick();

    expect(await screen.findByTestId("definition-preview")).toBeTruthy();
    expect(screen.getByText("Windows file shares (SMB)")).toBeTruthy();
    expect(screen.getByText(/smb-share 1\.0\.0/)).toBeTruthy();
    expect(screen.getByText("smbprotocol>=1.15,<2")).toBeTruthy();
    expect(screen.getByText("files.example.com:445")).toBeTruthy();
    expect(screen.getByText("SHARE_KEY")).toBeTruthy();
    expect(screen.getByText(/Read from the code after the build/)).toBeTruthy();
    expect(screen.getByText("Code (service.py), read-only")).toBeTruthy();
    expect(screen.getByTestId("definition-source").textContent).toBe("def main():\n    return 1\n");
    expect(screen.getByText(/sha256 aaaaaaaaaaaa/)).toBeTruthy();
    expect((screen.getByLabelText("Display name") as HTMLInputElement).value).toBe(
      "Windows file shares (SMB)"
    );
    expect(fetchStub.mock.calls.map(([, init]) => (init as RequestInit).method)).toEqual(["POST"]);
    expect(fetchStub.mock.calls.some(([url]) => String(url).endsWith("/import"))).toBe(false);
  });

  it("imports with the chosen name and hands over the new service's route", async () => {
    let sent: FormData | undefined;
    serve({
      [PREVIEW]: () => json(SERVICE_PREVIEW),
      [IMPORT]: (body) => {
        sent = body;
        return json({ kind: "service", server_id: "svc-9" }, 201);
      },
    });
    const { onImported } = renderPanel();
    const user = await pick();
    const name = await screen.findByLabelText("Display name");
    await user.clear(name);
    await user.type(name, "Our SMB shares");
    await user.click(screen.getByRole("button", { name: "Import" }));

    await waitFor(() => expect(onImported).toHaveBeenCalledWith("/admin/tools/services/svc-9"));
    expect(sent?.get("display_name")).toBe("Our SMB shares");
    expect((sent?.get("file") as File).name).toBe("definition.zip");
  });

  it("sends a workspace to the environment's page", async () => {
    serve({
      [PREVIEW]: () => json(WORKSPACE_PREVIEW),
      [IMPORT]: () => json({ kind: "workspace", server_id: "env-3" }, 201),
    });
    const { onImported } = renderPanel();
    const user = await pick("definition.yaml");
    expect(await screen.findByText("count_words")).toBeTruthy();
    expect(screen.queryByTestId("definition-source")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(onImported).toHaveBeenCalledWith("/admin/tools/environments/env-3"));
  });

  it("keeps the panel open on a taken name and imports once another is chosen", async () => {
    let attempt = 0;
    serve({
      [PREVIEW]: () => json(SERVICE_PREVIEW),
      [IMPORT]: () => {
        attempt += 1;
        return attempt === 1
          ? json({ detail: { code: "display_name_taken", message: "taken" } }, 409)
          : json({ kind: "service", server_id: "svc-2" }, 201);
      },
    });
    const { onImported } = renderPanel();
    const user = await pick();
    await user.click(await screen.findByRole("button", { name: "Import" }));

    expect(await screen.findByText(/already exists\. Choose another name/)).toBeTruthy();
    expect(onImported).not.toHaveBeenCalled();
    expect(screen.getByTestId("definition-preview")).toBeTruthy();
    const name = screen.getByLabelText("Display name");
    expect(name.getAttribute("aria-invalid")).toBe("true");
    await user.type(name, " 2");
    expect(screen.queryByText(/already exists/)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(onImported).toHaveBeenCalledWith("/admin/tools/services/svc-2"));
  });

  it("shows a refusal inline with the path it names and offers no import", async () => {
    serve({
      [PREVIEW]: () =>
        json(
          {
            detail: {
              code: "pip_package_invalid",
              field: "pip_packages[0]",
              message: "'x!' is not a valid pip requirement.",
            },
          },
          422
        ),
    });
    renderPanel();
    await pick();
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe("pip_packages[0]: 'x!' is not a valid pip requirement.");
    expect(screen.queryByRole("button", { name: "Import" })).toBeNull();
    expect(screen.queryByLabelText("Display name")).toBeNull();
  });

  it("shows a definition this CollHive cannot run and does not allow importing it", async () => {
    serve({
      [PREVIEW]: () =>
        json({
          ...SERVICE_PREVIEW,
          compatible: false,
          incompatible: {
            code: "context_api_unsupported",
            field: "requires.context_api",
            message: "The service needs the context API version 2; this CollHive provides 1.",
          },
        }),
    });
    renderPanel();
    await pick();
    expect((await screen.findByRole("alert")).textContent).toMatch(/context API version 2/);
    expect((screen.getByRole("button", { name: "Import" }) as HTMLButtonElement).disabled).toBe(
      true
    );
  });

  it("shows a refusal raised by the import itself and stays open", async () => {
    serve({
      [PREVIEW]: () => json(SERVICE_PREVIEW),
      [IMPORT]: () =>
        json(
          { detail: { code: "memory_out_of_range", field: "memory_mib", message: "Too much." } },
          422
        ),
    });
    const { onImported } = renderPanel();
    const user = await pick();
    await user.click(await screen.findByRole("button", { name: "Import" }));
    expect((await screen.findByRole("alert")).textContent).toBe("memory_mib: Too much.");
    expect(onImported).not.toHaveBeenCalled();
  });

  it("closes from Cancel", async () => {
    serve({ [PREVIEW]: () => json(SERVICE_PREVIEW) });
    const { onClose } = renderPanel();
    const user = await pick();
    await user.click(await screen.findByRole("button", { name: "Cancel" }));
    expect(onClose).toHaveBeenCalled();
  });

  it("ignores a stale preview: a fast second pick is what gets imported", async () => {
    let release: (r: Response) => void = () => {};
    let sentFile: FormData | undefined;
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const body = init?.body as FormData;
      const path = String(url).replace(API, "");
      if (path.endsWith("/preview")) {
        if ((body.get("file") as File).name === "a.zip") {
          return new Promise<Response>((resolve) => {
            release = resolve;
          });
        }
        return Promise.resolve(json(WORKSPACE_PREVIEW));
      }
      sentFile = body;
      return Promise.resolve(json({ kind: "workspace", server_id: "env-b" }, 201));
    });
    const { onImported } = renderPanel();
    const user = userEvent.setup();
    const input = screen.getByLabelText("Definition file");
    await user.upload(input, new File(["a"], "a.zip"));
    await user.upload(input, new File(["b"], "b.zip"));
    expect(await screen.findByText("Text tools")).toBeTruthy();

    release(json(SERVICE_PREVIEW)); // file A's preview answers last
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.getByText("Text tools")).toBeTruthy();
    expect(screen.queryByText("Windows file shares (SMB)")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(onImported).toHaveBeenCalledWith("/admin/tools/environments/env-b"));
    expect((sentFile?.get("file") as File).name).toBe("b.zip");
  });
});

describe("Import definition with a size", () => {
  const RUNNERS = "GET /api/admin/system/sandbox-runners";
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
  const RUNNER_LIST = {
    runners: [
      runner({}),
      runner({
        id: "r2",
        display_name: "Big box",
        is_default: false,
        max_cpus: 8,
        max_memory_mib: 16384,
        max_work_mib: 8192,
      }),
      runner({
        id: "r3",
        display_name: "Mid box",
        is_default: false,
        max_cpus: 4,
        max_memory_mib: 8192,
        max_work_mib: 4096,
      }),
    ],
    implicit_default: null,
  };
  const SIZED = {
    ...WORKSPACE_PREVIEW,
    needs: { ...WORKSPACE_PREVIEW.needs, cpus: 6, memory_mib: 8192, work_mib: 4096 },
  };

  it("shows nothing about runners for a definition that carries no size", async () => {
    serve({ [PREVIEW]: () => json(WORKSPACE_PREVIEW), [RUNNERS]: () => json(RUNNER_LIST) });
    renderPanel();
    await pick();
    await screen.findByTestId("definition-preview");
    expect(screen.queryByTestId("definition-size")).toBeNull();
    expect(screen.queryByLabelText("Runs on")).toBeNull();
  });

  it("shows what it asks for, and a Runs on select with a runner too small shown and not choosable", async () => {
    serve({ [PREVIEW]: () => json(SIZED), [RUNNERS]: () => json(RUNNER_LIST) });
    renderPanel();
    await pick();
    expect(await screen.findByTestId("definition-size")).toHaveTextContent(
      "Asks for 6 CPUs · 8 GiB · 4 GiB work space"
    );
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(3));
    const options = Array.from(select.options);
    expect(options.map((o) => o.text)).toEqual([
      "Default (Local) (too small: max 1 CPU)",
      "Big box",
      "Mid box (too small: max 4 CPUs)",
    ]);
    expect(options[0].value).toBe("");
    expect(options[2].disabled).toBe(true);
    expect(options[1].disabled).toBe(false);
  });

  it("sends the chosen runner with the import, and none when the default is left", async () => {
    let imported: FormData | undefined;
    serve({
      [PREVIEW]: () => json(SIZED),
      [RUNNERS]: () => json(RUNNER_LIST),
      [IMPORT]: (body) => {
        imported = body;
        return json({ kind: "workspace", server_id: "w1", display_name: "Text tools" }, 201);
      },
    });
    const { onImported } = renderPanel();
    const user = await pick();
    const select = await screen.findByLabelText("Runs on");
    await waitFor(() => expect((select as HTMLSelectElement).options.length).toBe(3));
    await user.selectOptions(select, "r2");
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(onImported).toHaveBeenCalled());
    expect(imported?.get("runner_id")).toBe("r2");
  });

  it("sends no runner when the default is kept", async () => {
    let imported: FormData | undefined;
    serve({
      [PREVIEW]: () => json(SIZED),
      [RUNNERS]: () => json(RUNNER_LIST),
      [IMPORT]: (body) => {
        imported = body;
        return json({ kind: "workspace", server_id: "w1", display_name: "Text tools" }, 201);
      },
    });
    const { onImported } = renderPanel();
    const user = await pick();
    await screen.findByLabelText("Runs on");
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(onImported).toHaveBeenCalled());
    expect(imported?.has("runner_id")).toBe(false);
  });

  it("shows the refusal with the numbers when the default is too small", async () => {
    serve({
      [PREVIEW]: () => json(SIZED),
      [RUNNERS]: () => json(RUNNER_LIST),
      [IMPORT]: () =>
        json(
          {
            detail: {
              code: "size_exceeds_runner",
              field: "cpus",
              message:
                "«Text tools» asks for 6 CPUs; the «Local» sandbox runner allows at most 1 CPU per sandbox.",
              runner_id: "r-big",
            },
          },
          422
        ),
    });
    renderPanel();
    const user = await pick();
    await screen.findByLabelText("Runs on");
    await user.click(screen.getByRole("button", { name: "Import" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "«Text tools» asks for 6 CPUs; the «Local» sandbox runner allows at most 1 CPU per sandbox."
    );
    // No "memory_mib:" in front of the record's own sentence.
    expect(alert.textContent?.startsWith("«Text tools»")).toBe(true);
    expect(within(alert).getByTestId("sandbox-refusal-link")).toHaveAttribute(
      "href",
      "/admin/system?tab=sandbox-runners&runner=r-big"
    );
  });

  it("shows a refusal that names no runner without a link", async () => {
    serve({
      [PREVIEW]: () => json(SIZED),
      [RUNNERS]: () => json(RUNNER_LIST),
      [IMPORT]: () =>
        json({ detail: { code: "size_exceeds_runner", field: "cpus", message: "Too big." } }, 422),
    });
    renderPanel();
    const user = await pick();
    await screen.findByLabelText("Runs on");
    await user.click(screen.getByRole("button", { name: "Import" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Too big.");
    expect(screen.queryByTestId("sandbox-refusal-link")).toBeNull();
  });
});

describe("Import definition that asks for a GPU", () => {
  const RUNNERS = "GET /api/admin/system/sandbox-runners";
  const L4 = { id: "nvidia:0", vendor: "nvidia", model: "NVIDIA L4", memory_mib: 24576 };
  const MI210 = { id: "amd:renderD129", vendor: "amd", model: "AMD Instinct", memory_mib: 65536 };
  const runner = (over: Record<string, unknown>) => ({
    id: "r1",
    display_name: "Local",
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
  const RUNNER_LIST = {
    runners: [
      runner({}),
      runner({
        id: "r2",
        display_name: "Render box",
        is_default: false,
        dedicated: true,
        gpus: [L4],
      }),
      runner({ id: "r3", display_name: "Shared box", is_default: false, gpus: [L4] }),
      runner({ id: "r4", display_name: "Bare box", is_default: false, dedicated: true }),
      runner({
        id: "r5",
        display_name: "AMD box",
        is_default: false,
        dedicated: true,
        gpus: [MI210],
      }),
    ],
    implicit_default: null,
  };
  const withGpu = (gpu: string) => ({
    ...WORKSPACE_PREVIEW,
    needs: { ...WORKSPACE_PREVIEW.needs, gpu },
  });

  it("shows what it asks for, per kind, and nothing for a GPU-free definition", async () => {
    for (const [gpu, text] of [
      ["nvidia", "Asks for a GPU (NVIDIA)"],
      ["amd", "Asks for a GPU (AMD)"],
      ["intel", "Asks for a GPU (Intel)"],
      ["any", "Asks for a GPU"],
    ] as const) {
      serve({ [PREVIEW]: () => json(withGpu(gpu)), [RUNNERS]: () => json(RUNNER_LIST) });
      renderPanel();
      await pick();
      expect(await screen.findByTestId("definition-gpu")).toHaveTextContent(text);
      cleanup();
    }
    serve({ [PREVIEW]: () => json(withGpu("none")), [RUNNERS]: () => json(RUNNER_LIST) });
    renderPanel();
    await pick();
    await screen.findByTestId("definition-preview");
    expect(screen.queryByTestId("definition-gpu")).toBeNull();
    expect(screen.queryByLabelText("Runs on")).toBeNull();
  });

  it("offers only the runners that can serve the GPU, the others shown with the reason", async () => {
    serve({ [PREVIEW]: () => json(withGpu("nvidia")), [RUNNERS]: () => json(RUNNER_LIST) });
    renderPanel();
    await pick();
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(5));
    const options = Array.from(select.options);
    expect(options.map((o) => o.text)).toEqual([
      "Default (Local) (not dedicated)",
      "Render box",
      "Shared box (not dedicated)",
      "Bare box (no GPU)",
      "AMD box (no GPU)",
    ]);
    expect(options.map((o) => o.disabled)).toEqual([true, false, true, true, true]);
  });

  it("an AMD definition fits the AMD runner and not the NVIDIA one; any fits both", async () => {
    serve({ [PREVIEW]: () => json(withGpu("amd")), [RUNNERS]: () => json(RUNNER_LIST) });
    renderPanel();
    await pick();
    let select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(5));
    expect(Array.from(select.options).map((o) => o.disabled)).toEqual([
      true,
      true,
      true,
      true,
      false,
    ]);
    cleanup();
    serve({ [PREVIEW]: () => json(withGpu("any")), [RUNNERS]: () => json(RUNNER_LIST) });
    renderPanel();
    await pick();
    select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await waitFor(() => expect(select.options.length).toBe(5));
    expect(Array.from(select.options).map((o) => o.disabled)).toEqual([
      true,
      false,
      true,
      true,
      false,
    ]);
  });

  it("sends the chosen runner with the import", async () => {
    let imported: FormData | undefined;
    serve({
      [PREVIEW]: () => json(withGpu("nvidia")),
      [RUNNERS]: () => json(RUNNER_LIST),
      [IMPORT]: (body) => {
        imported = body;
        return json({ kind: "workspace", server_id: "w1", display_name: "Text tools" }, 201);
      },
    });
    const { onImported } = renderPanel();
    const user = await pick();
    const select = await screen.findByLabelText("Runs on");
    await waitFor(() => expect((select as HTMLSelectElement).options.length).toBe(5));
    await user.selectOptions(select, "r2");
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(onImported).toHaveBeenCalled());
    expect(imported?.get("runner_id")).toBe("r2");
  });

  it("shows the server's reason when the default cannot serve it", async () => {
    serve({
      [PREVIEW]: () => json(withGpu("nvidia")),
      [RUNNERS]: () => json({ runners: [], implicit_default: null }),
      [IMPORT]: () =>
        json(
          {
            detail: {
              code: "runner_not_dedicated",
              field: "gpu",
              message:
                "«Local» is not dedicated to GPU sandboxes. Mark it dedicated on the Sandbox runners page, or choose another runner.",
            },
          },
          422
        ),
    });
    renderPanel();
    const user = await pick();
    await screen.findByLabelText("Runs on");
    await user.click(screen.getByRole("button", { name: "Import" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "«Local» is not dedicated to GPU sandboxes."
    );
  });
});
