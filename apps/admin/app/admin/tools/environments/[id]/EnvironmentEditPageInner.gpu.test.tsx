/**
 * Sociable tests for an environment's GPU on `/admin/tools/environments/[id]`.
 *
 * Cluster: EnvironmentEditPageInner -> EnvironmentForm -> EnvironmentSizeCard (the GPU select)
 * and RunsOnField -> lib/sandboxGpus / lib/executionEnvironments -> useClient (real) -> fetch
 * (seam). External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. The GPU select offers None (the default), Any, NVIDIA, AMD and Intel with the helper text.
 *   2. An option the environment's runner cannot serve shows its reason and cannot be chosen;
 *      a runner that serves it leaves it on offer.
 *   3. A GPU is sent only when it was changed; an ordinary save never carries it.
 *   4. A server refusal lands under the select, with the reason.
 *   5. Runs on: a runner that is not dedicated, or reports no matching GPU, is shown with its
 *      reason and cannot be chosen for an environment that asks for a GPU.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { EnvironmentEditPageInner } from "./EnvironmentEditPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/tools/environments/env-1",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const ENV = {
  id: "env-1",
  display_name: "Render box",
  enabled: true,
  base_image: "debian:trixie-slim",
  packages: ["blender"],
  python_enabled: false,
  node_enabled: false,
  pip_packages: [],
  npm_packages: [],
  allow_install_scripts: false,
  internet_access: false,
  exec_tool_enabled: true,
  idle_timeout_seconds: 900,
  max_lifetime_seconds: 7200,
  max_instances: 2,
  helper_max_count: 20,
  helper_max_bytes: 65536,
  tools: [],
  manifest_tool_names: ["session_start", "session_end", "exec"],
  image_hash: "h1",
  image_status: "ready",
  latest_build: null,
  definition_fingerprint: "f1",
  test_status: "untested",
  latest_test: null,
  gpu: "none",
  created_at: "2026-10-13T00:00:00Z",
  updated_at: "2026-10-13T00:00:00Z",
};

const L4 = { id: "nvidia:0", vendor: "nvidia", model: "NVIDIA L4", memory_mib: 24576 };
const MI210 = { id: "amd:renderD129", vendor: "amd", model: "AMD Instinct", memory_mib: 65536 };
const ARC = {
  id: "intel:renderD128",
  vendor: "intel",
  model: "Intel GPU 0x56a0",
  memory_mib: null,
};

const BASE_RUNNER = {
  has_token: true,
  enabled: true,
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
};

/** The runner the environment resolves to, as its response carries it. */
function runnerRef(over: Record<string, unknown>) {
  return {
    id: "r1",
    display_name: "Render box",
    is_default: true,
    enabled: true,
    check_ok: true,
    default_cpus: 1,
    default_memory_mib: 2048,
    default_work_mib: 1024,
    max_cpus: 1,
    max_memory_mib: 2048,
    max_work_mib: 1024,
    dedicated: false,
    gpus: [],
    ...over,
  };
}

function route(
  env: Record<string, unknown>,
  patches: Record<string, unknown>[],
  opts: { refuse?: Record<string, unknown>; runners?: Record<string, unknown>[] } = {}
) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/api/admin/system/sandbox-runners")) {
      return Promise.resolve(jsonResponse({ runners: opts.runners ?? [], implicit_default: null }));
    }
    if (url.endsWith("/api/admin/tools/environments/env-1")) {
      if (method === "PATCH") {
        const body = JSON.parse(String(init?.body));
        patches.push(body);
        if (opts.refuse) return Promise.resolve(jsonResponse({ detail: opts.refuse }, 422));
        return Promise.resolve(jsonResponse({ ...env, ...body }));
      }
      return Promise.resolve(jsonResponse(env));
    }
    if (/\/env-1\/(builds|tests)$/.test(url)) return Promise.resolve(jsonResponse([]));
    if (url.endsWith("/env-1/helpers")) return Promise.resolve(jsonResponse([]));
    return Promise.resolve(jsonResponse({}));
  });
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <EnvironmentEditPageInner environmentId="env-1" />
    </AuthProvider>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
});

function optionTexts(select: HTMLElement): string[] {
  return within(select)
    .getAllByRole("option")
    .map((o) => o.textContent ?? "");
}

describe("Environment GPU select", () => {
  it("offers None, Any, NVIDIA, AMD and Intel, None selected, with the helper text", async () => {
    route({ ...ENV, runner: runnerRef({ dedicated: true, gpus: [L4, MI210, ARC] }) }, []);
    renderPage();
    const card = await screen.findByTestId("environment-size");
    const select = within(card).getByLabelText("GPU") as HTMLSelectElement;
    expect(optionTexts(select)).toEqual(["None", "Any", "NVIDIA", "AMD", "Intel"]);
    expect(select.value).toBe("none");
    expect(card).toHaveTextContent(
      "A GPU runs only on a runner dedicated to GPU sandboxes. One GPU per session; a session waits for none: it is refused when all are in use."
    );
  });

  it("shows the reason on an option the runner cannot serve and does not let it be chosen", async () => {
    // Dedicated and reporting only an NVIDIA GPU: AMD is out, Any and NVIDIA are fine.
    route({ ...ENV, runner: runnerRef({ dedicated: true, gpus: [L4] }) }, []);
    renderPage();
    const select = (await screen.findByLabelText("GPU")) as HTMLSelectElement;
    expect(optionTexts(select)).toEqual([
      "None",
      "Any",
      "NVIDIA",
      "AMD (Render box reports none)",
      "Intel (Render box reports none)",
    ]);
    const options = within(select).getAllByRole("option") as HTMLOptionElement[];
    expect(options.map((o) => o.disabled)).toEqual([false, false, false, true, true]);
  });

  it("says a runner that is not dedicated serves no GPU option, whatever it reports", async () => {
    route({ ...ENV, runner: runnerRef({ dedicated: false, gpus: [L4, MI210] }) }, []);
    renderPage();
    const select = (await screen.findByLabelText("GPU")) as HTMLSelectElement;
    expect(optionTexts(select)).toEqual([
      "None",
      "Any (Render box is not dedicated)",
      "NVIDIA (Render box is not dedicated)",
      "AMD (Render box is not dedicated)",
      "Intel (Render box is not dedicated)",
    ]);
    const options = within(select).getAllByRole("option") as HTMLOptionElement[];
    expect(options.map((o) => o.disabled)).toEqual([false, true, true, true, true]);
  });

  it("keeps a stored GPU the runner has since lost selected, so a save of something else does not drop it", async () => {
    const patches: Record<string, unknown>[] = [];
    route({ ...ENV, gpu: "nvidia", runner: runnerRef({ dedicated: true, gpus: [] }) }, patches);
    const user = userEvent.setup();
    renderPage();
    const select = (await screen.findByLabelText("GPU")) as HTMLSelectElement;
    expect(select.value).toBe("nvidia");
    const name = screen.getByLabelText("Display name");
    await user.clear(name);
    await user.type(name, "Render farm");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(Object.keys(patches[0])).not.toContain("gpu");
  });

  it("an ordinary save sends no GPU, even for an environment that asks for one", async () => {
    const patches: Record<string, unknown>[] = [];
    route({ ...ENV, gpu: "any", runner: runnerRef({ dedicated: true, gpus: [L4] }) }, patches);
    const user = userEvent.setup();
    renderPage();
    const name = await screen.findByLabelText("Display name");
    await user.clear(name);
    await user.type(name, "Render farm");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(Object.keys(patches[0])).not.toContain("gpu");
  });

  it("sends the GPU once it is changed, and not again on the next save", async () => {
    const patches: Record<string, unknown>[] = [];
    route({ ...ENV, runner: runnerRef({ dedicated: true, gpus: [L4] }) }, patches);
    const user = userEvent.setup();
    renderPage();
    await user.selectOptions(await screen.findByLabelText("GPU"), "nvidia");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toMatchObject({ gpu: "nvidia" });
    const name = screen.getByLabelText("Display name");
    await user.clear(name);
    await user.type(name, "Render farm");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(2));
    expect(Object.keys(patches[1])).not.toContain("gpu");
  });

  it("clearing the GPU sends none", async () => {
    const patches: Record<string, unknown>[] = [];
    route({ ...ENV, gpu: "any", runner: runnerRef({ dedicated: true, gpus: [L4] }) }, patches);
    const user = userEvent.setup();
    renderPage();
    await user.selectOptions(await screen.findByLabelText("GPU"), "none");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toMatchObject({ gpu: "none" });
  });

  it("shows the server's reason under the select when it refuses the GPU", async () => {
    // The page was loaded while the runner was dedicated; it lost the flag before the save.
    const patches: Record<string, unknown>[] = [];
    route({ ...ENV, runner: runnerRef({ dedicated: true, gpus: [L4] }) }, patches, {
      refuse: {
        code: "runner_not_dedicated",
        field: "gpu",
        message:
          "«Render box» is not dedicated to GPU sandboxes. Mark it dedicated on the Sandbox runners page, or choose another runner.",
      },
    });
    const user = userEvent.setup();
    renderPage();
    const select = (await screen.findByLabelText("GPU")) as HTMLSelectElement;
    await user.selectOptions(select, "nvidia");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText(/«Render box» is not dedicated to GPU sandboxes\./)
    ).toBeInTheDocument();
    expect(select).toHaveAttribute("aria-invalid", "true");
    expect(screen.queryByTestId("environment-form-error")).toBeNull();
  });
});

describe("Runs on for an environment that asks for a GPU", () => {
  const runners = [
    {
      ...BASE_RUNNER,
      id: "r1",
      display_name: "Render box",
      is_default: true,
      dedicated: true,
      gpus: [L4],
    },
    {
      ...BASE_RUNNER,
      id: "r2",
      display_name: "Shared box",
      is_default: false,
      dedicated: false,
      gpus: [L4],
    },
    {
      ...BASE_RUNNER,
      id: "r3",
      display_name: "Bare box",
      is_default: false,
      dedicated: true,
      gpus: [],
    },
    {
      ...BASE_RUNNER,
      id: "r4",
      display_name: "AMD box",
      is_default: false,
      dedicated: true,
      gpus: [MI210],
    },
  ];

  it("shows a runner with no GPU or not dedicated with its reason, not choosable", async () => {
    route(
      {
        ...ENV,
        gpu: "nvidia",
        runner_id: null,
        runner: runnerRef({ dedicated: true, gpus: [L4] }),
      },
      [],
      { runners }
    );
    renderPage();
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await screen.findByRole("option", { name: /Shared box/ });
    expect(optionTexts(select)).toEqual([
      "Default (Render box)",
      "Render box",
      "Shared box (not dedicated)",
      "Bare box (no GPU)",
      "AMD box (no GPU)",
    ]);
    const options = within(select).getAllByRole("option") as HTMLOptionElement[];
    expect(options.map((o) => o.disabled)).toEqual([false, false, true, true, true]);
  });

  it("offers every runner to an environment that asks for no GPU", async () => {
    route({ ...ENV, runner_id: null, runner: runnerRef({}) }, [], { runners });
    renderPage();
    const select = (await screen.findByLabelText("Runs on")) as HTMLSelectElement;
    await screen.findByRole("option", { name: "Shared box" });
    expect(
      (within(select).getAllByRole("option") as HTMLOptionElement[]).every((o) => !o.disabled)
    ).toBe(true);
  });
});
