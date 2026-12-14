/**
 * Sociable tests for the GPU part of Admin -> System -> Sandbox runners.
 *
 * Cluster: SandboxRunnersTab -> SandboxRunnerPanel / SandboxRunnerGpuFields /
 * SandboxRunnerDedicatedConfirm / SandboxRunnerConflictNotice / CheckboxField -> lib/sandboxGpus
 * -> useClient (real) -> the api-client -> fetch (seam). External seams mocked: fetch.
 *
 * Behaviour verified:
 *   1. The list marks a dedicated runner "GPU" with its count ("2 GPUs, 1 free").
 *   2. The panel's Dedicated checkbox is off by default; checking it shows the warning.
 *   3. Saving with it newly checked asks in place first, with the same text; nothing is sent
 *      until the admin confirms, and Cancel sends nothing.
 *   4. Once the runner has been checked, the panel lists its GPUs and who holds each; a runner
 *      that reports GPUs without the flag says it never gets a GPU sandbox.
 *   5. Clearing the flag while environments ask for a GPU is refused in place, listing them as
 *      links; so is making such a runner the default.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { SandboxRunnersTab } from "./SandboxRunnersTab";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => "/admin/system",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const API = "/api/admin/system/sandbox-runners";
const WARNING =
  "Runs GPU sandboxes: a sandbox escape through the GPU driver lands on this host. Keep nothing else on it.";

function json(data: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const L4 = { id: "nvidia:0", vendor: "nvidia", model: "NVIDIA L4", memory_mib: 24576 };
const L4_TWO = { id: "nvidia:1", vendor: "nvidia", model: "NVIDIA L4", memory_mib: 24576 };

function runner(over: Record<string, unknown> = {}) {
  return {
    id: "r1",
    display_name: "Render box",
    base_url: "https://render.test:8100",
    has_token: true,
    tls_ca: null,
    enabled: true,
    is_default: true,
    checked_at: new Date().toISOString(),
    check_ok: true,
    check_error: null,
    reported_runner_id: "default",
    default_cpus: 1,
    default_memory_mib: 2048,
    default_work_mib: 1024,
    max_cpus: 1,
    max_memory_mib: 2048,
    max_work_mib: 1024,
    host_cpus: null,
    host_memory_mib: null,
    dedicated: false,
    gpus: [],
    in_use: { environments: 0, services: 0, live_sessions: 0, live_containers: 0 },
    created_at: "2026-11-04T08:00:00Z",
    updated_at: "2026-11-04T08:00:00Z",
    ...over,
  };
}

const gpuRunner = (over: Record<string, unknown> = {}) =>
  runner({
    dedicated: true,
    gpus: [
      { ...L4, in_use_by: { environment_id: "e1", environment_name: "Render env" } },
      { ...L4_TWO, in_use_by: null },
    ],
    ...over,
  });

type Handler = (init: RequestInit, url: string) => Response | Promise<Response>;
let routes: Record<string, Handler>;

function calls(method: string, suffix = ""): { url: string; body: unknown }[] {
  return fetchStub.mock.calls
    .filter(
      ([url, init]) => (init?.method ?? "GET") === method && String(url).includes(API + suffix)
    )
    .map(([url, init]) => ({
      url: String(url),
      body: init?.body ? JSON.parse(init.body as string) : undefined,
    }));
}

beforeEach(() => {
  fetchStub.mockReset();
  routes = {};
  fetchStub.mockImplementation(async (url: string, init: RequestInit = {}) => {
    const key = `${init.method ?? "GET"} ${String(url).replace("http://localhost:8000", "").split("?")[0]}`;
    const handler = routes[key];
    if (!handler) throw new Error(`unrouted ${key}`);
    return handler(init, String(url));
  });
});

function listRoute(runners: unknown[]) {
  routes[`GET ${API}`] = () => json({ runners, implicit_default: null });
}

function renderTab() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <SandboxRunnersTab />
    </AuthProvider>
  );
}

async function pickAction(name: string, action: string) {
  await userEvent.click(await screen.findByRole("button", { name: `Actions for ${name}` }));
  await userEvent.click(screen.getByRole("menuitem", { name: action }));
}

describe("Sandbox runners tab, GPUs", () => {
  it("marks a dedicated runner with GPU and how many of its GPUs are free", async () => {
    listRoute([gpuRunner(), runner({ id: "r2", display_name: "Plain box", is_default: false })]);
    renderTab();
    expect(await screen.findByTestId("runner-gpu-count-r1")).toHaveTextContent("2 GPUs, 1 free");
    const rows = screen.getAllByRole("row");
    const render_ = rows.find((r) => within(r).queryByText("Render box"));
    const plain = rows.find((r) => within(r).queryByText("Plain box"));
    expect(within(render_ as HTMLElement).getByText("GPU")).toBeInTheDocument();
    expect(within(plain as HTMLElement).queryByText("GPU")).toBeNull();
    expect(screen.queryByTestId("runner-gpu-count-r2")).toBeNull();
  });

  it("shows no GPU count for a dedicated runner that has reported none", async () => {
    listRoute([runner({ dedicated: true })]);
    renderTab();
    await screen.findByText("Render box");
    expect(screen.getByText("GPU")).toBeInTheDocument();
    expect(screen.queryByTestId("runner-gpu-count-r1")).toBeNull();
  });

  it("counts one GPU in the singular", async () => {
    listRoute([gpuRunner({ gpus: [{ ...L4, in_use_by: null }] })]);
    renderTab();
    expect(await screen.findByTestId("runner-gpu-count-r1")).toHaveTextContent("1 GPU, 1 free");
  });
});

describe("Sandbox runner panel, GPU sandboxes", () => {
  it("has the Dedicated checkbox off by default and shows the warning once it is checked", async () => {
    listRoute([runner()]);
    renderTab();
    await pickAction("Render box", "Edit");
    const box = screen.getByRole("checkbox", { name: "Dedicated to GPU sandboxes" });
    expect(box).not.toBeChecked();
    expect(screen.queryByTestId("sandbox-runner-dedicated-warning")).toBeNull();
    await userEvent.click(box);
    expect(screen.getByTestId("sandbox-runner-dedicated-warning")).toHaveTextContent(WARNING);
  });

  it("lists the GPUs the runner reported and who holds each", async () => {
    listRoute([gpuRunner()]);
    renderTab();
    await pickAction("Render box", "Edit");
    const list = screen.getByTestId("runner-gpus");
    expect(
      within(list)
        .getAllByRole("listitem")
        .map((li) => li.textContent)
    ).toEqual(["NVIDIA L4 · 24 GiB · in use by «Render env»", "NVIDIA L4 · 24 GiB · free"]);
    expect(screen.queryByText(/runs GPU sandboxes only when it is dedicated/)).toBeNull();
  });

  it("lists an Intel GPU with its vendor and says memory not reported when it reports none", async () => {
    const arc = {
      id: "intel:renderD128",
      vendor: "intel",
      model: "Intel GPU 0x56a0",
      memory_mib: null,
    };
    listRoute([gpuRunner({ gpus: [{ ...arc, in_use_by: null }] })]);
    renderTab();
    await pickAction("Render box", "Edit");
    expect(
      within(screen.getByTestId("runner-gpus"))
        .getAllByRole("listitem")
        .map((li) => li.textContent)
    ).toEqual(["Intel GPU 0x56a0 · memory not reported · free"]);
  });

  it("says a runner that reports GPUs without the flag never gets a GPU sandbox", async () => {
    listRoute([gpuRunner({ dedicated: false })]);
    renderTab();
    await pickAction("Render box", "Edit");
    expect(
      screen.getByText(
        "This runner offers GPUs, but runs GPU sandboxes only when it is dedicated to them."
      )
    ).toBeInTheDocument();
  });

  it("lists no GPUs before the runner has been checked", async () => {
    listRoute([gpuRunner({ checked_at: null, check_ok: null })]);
    renderTab();
    await pickAction("Render box", "Edit");
    expect(screen.queryByTestId("runner-gpus")).toBeNull();
  });

  it("asks in place, with the same text, before saving a newly dedicated runner, and sends nothing until confirmed", async () => {
    listRoute([runner()]);
    routes[`PATCH ${API}/r1`] = () => json(runner({ dedicated: true }));
    routes[`POST ${API}/r1/check`] = () => json(runner({ dedicated: true }));
    renderTab();
    await pickAction("Render box", "Edit");
    await userEvent.click(screen.getByRole("checkbox", { name: "Dedicated to GPU sandboxes" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const confirm = await screen.findByTestId("sandbox-runner-dedicated-confirm");
    expect(confirm).toHaveTextContent(WARNING);
    expect(calls("PATCH")).toHaveLength(0);
    await userEvent.click(within(confirm).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PATCH")).toHaveLength(1));
    expect(calls("PATCH")[0].body).toEqual({ dedicated: true });
    expect(screen.queryByTestId("sandbox-runner-dedicated-confirm")).toBeNull();
  });

  it("the main Save cannot save past the open confirmation", async () => {
    listRoute([runner()]);
    routes[`PATCH ${API}/r1`] = () => json(runner({ dedicated: true }));
    routes[`POST ${API}/r1/check`] = () => json(runner({ dedicated: true }));
    renderTab();
    await pickAction("Render box", "Edit");
    await userEvent.click(screen.getByRole("checkbox", { name: "Dedicated to GPU sandboxes" }));
    const main = screen.getByRole("button", { name: "Save" });
    await userEvent.click(main);
    await screen.findByTestId("sandbox-runner-dedicated-confirm");
    expect(main).toBeDisabled();
    await userEvent.click(main);
    expect(calls("PATCH")).toHaveLength(0);
    // Cancelling the question gives the main Save back.
    await userEvent.click(
      within(screen.getByTestId("sandbox-runner-dedicated-confirm")).getByRole("button", {
        name: "Cancel",
      })
    );
    expect(main).toBeEnabled();
  });

  it("Cancel in the confirmation sends nothing and keeps the form as typed", async () => {
    listRoute([runner()]);
    renderTab();
    await pickAction("Render box", "Edit");
    const box = screen.getByRole("checkbox", { name: "Dedicated to GPU sandboxes" });
    await userEvent.click(box);
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const confirm = await screen.findByTestId("sandbox-runner-dedicated-confirm");
    await userEvent.click(within(confirm).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByTestId("sandbox-runner-dedicated-confirm")).toBeNull();
    expect(box).toBeChecked();
    expect(calls("PATCH")).toHaveLength(0);
  });

  it("does not ask when something else is saved on a runner that is already dedicated", async () => {
    listRoute([gpuRunner()]);
    routes[`PATCH ${API}/r1`] = () => json(gpuRunner({ display_name: "Render 2" }));
    routes[`POST ${API}/r1/check`] = () => json(gpuRunner({ display_name: "Render 2" }));
    renderTab();
    await pickAction("Render box", "Edit");
    const name = screen.getByLabelText("Display name");
    await userEvent.clear(name);
    await userEvent.type(name, "Render 2");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PATCH")).toHaveLength(1));
    expect(calls("PATCH")[0].body).toEqual({ display_name: "Render 2" });
    expect(screen.queryByTestId("sandbox-runner-dedicated-confirm")).toBeNull();
  });

  it("asks before adding a runner that is dedicated, and sends the flag only then", async () => {
    listRoute([]);
    routes[`POST ${API}`] = () => json(runner({ dedicated: true }), 201);
    routes[`POST ${API}/r1/check`] = () => json(runner({ dedicated: true }));
    renderTab();
    await userEvent.click(await screen.findByRole("button", { name: "Add runner" }));
    await userEvent.type(screen.getByLabelText("Display name"), "Render box");
    await userEvent.type(screen.getByLabelText("Address"), "https://render.test:8100");
    await userEvent.click(screen.getByRole("checkbox", { name: "Dedicated to GPU sandboxes" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const confirm = await screen.findByTestId("sandbox-runner-dedicated-confirm");
    expect(calls("POST")).toHaveLength(0);
    await userEvent.click(within(confirm).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("POST", "/r1/check")).toHaveLength(1));
    expect(calls("POST")[0].body).toEqual({
      display_name: "Render box",
      base_url: "https://render.test:8100",
      dedicated: true,
    });
  });

  it("adds a plain runner with no flag and no question", async () => {
    listRoute([]);
    routes[`POST ${API}`] = () => json(runner(), 201);
    routes[`POST ${API}/r1/check`] = () => json(runner());
    renderTab();
    await userEvent.click(await screen.findByRole("button", { name: "Add runner" }));
    await userEvent.type(screen.getByLabelText("Display name"), "Render box");
    await userEvent.type(screen.getByLabelText("Address"), "https://render.test:8100");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("POST", "/r1/check")).toHaveLength(1));
    expect(calls("POST")[0].body).toEqual({
      display_name: "Render box",
      base_url: "https://render.test:8100",
    });
  });

  it("clears the flag without a question and sends dedicated false", async () => {
    listRoute([gpuRunner()]);
    routes[`PATCH ${API}/r1`] = () => json(gpuRunner({ dedicated: false }));
    routes[`POST ${API}/r1/check`] = () => json(gpuRunner({ dedicated: false }));
    renderTab();
    await pickAction("Render box", "Edit");
    await userEvent.click(screen.getByRole("checkbox", { name: "Dedicated to GPU sandboxes" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(calls("PATCH")).toHaveLength(1));
    expect(calls("PATCH")[0].body).toEqual({ dedicated: false });
    expect(screen.queryByTestId("sandbox-runner-dedicated-confirm")).toBeNull();
  });

  it("refuses clearing the flag in place while environments ask for a GPU, listing them as links", async () => {
    listRoute([gpuRunner()]);
    routes[`PATCH ${API}/r1`] = () =>
      json(
        {
          detail: {
            code: "runner_needed_for_gpu",
            message:
              "«Render box» cannot stop being dedicated to GPU sandboxes. Environments that ask for a GPU: «Env A», «Env B».",
            records: [
              { kind: "environment", id: "e1", display_name: "Env A" },
              { kind: "environment", id: "e2", display_name: "Env B" },
            ],
            more: 4,
          },
        },
        409
      );
    renderTab();
    await pickAction("Render box", "Edit");
    await userEvent.click(screen.getByRole("checkbox", { name: "Dedicated to GPU sandboxes" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    const notice = await screen.findByTestId("sandbox-runner-conflict");
    expect(notice).toHaveTextContent("cannot stop being dedicated to GPU sandboxes");
    expect(within(notice).getByRole("link", { name: "Env A" })).toHaveAttribute(
      "href",
      "/admin/tools/environments/e1"
    );
    expect(within(notice).getByRole("link", { name: "Env B" })).toHaveAttribute(
      "href",
      "/admin/tools/environments/e2"
    );
    expect(notice).toHaveTextContent("and 4 more");
    expect(calls("POST", "/r1/check")).toHaveLength(0);
    expect(screen.queryByText(/already exists/)).toBeNull();
  });

  it("refuses making a runner the default while followers need a GPU it lacks, in the row notice", async () => {
    listRoute([gpuRunner(), runner({ id: "r2", display_name: "Plain box", is_default: false })]);
    routes[`POST ${API}/r2/default`] = () =>
      json(
        {
          detail: {
            code: "runner_needed_for_gpu",
            message:
              "«Plain box» cannot be the default runner. Environments that ask for a GPU: «Env A».",
            records: [{ kind: "environment", id: "e1", display_name: "Env A" }],
            more: 0,
          },
        },
        409
      );
    renderTab();
    await pickAction("Plain box", "Make default");
    const notice = await screen.findByTestId("sandbox-runner-conflict");
    expect(notice).toHaveTextContent("«Plain box» cannot be the default runner.");
    expect(within(notice).getByRole("link", { name: "Env A" })).toBeInTheDocument();
  });
});
