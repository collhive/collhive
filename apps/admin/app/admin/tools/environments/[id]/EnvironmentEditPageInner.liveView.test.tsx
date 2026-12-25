/**
 * Sociable tests for a declared tool's live view on `/admin/tools/environments/[id]`.
 *
 * Cluster: EnvironmentEditPageInner -> EnvironmentForm -> ToolsEditor / ToolEditor (the
 * "Live view" box) and EnvironmentSettingsFields (the two limits) -> lib/executionEnvironments
 * -> useClient (real) -> fetch (seam). External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. A stored tool shows its live view box off by default and "live view" in its summary only
 *      when on; the limits show the environment's values.
 *   2. Ticking the box and saving sends `live_view` on that tool and the limits.
 *   3. A limit out of range is refused before a request, with the range in the message.
 *   4. A server refusal of a limit lands under its field.
 */
import { render, screen, waitFor } from "@testing-library/react";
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

const WATCH = {
  name: "watch",
  description: "Watch the render",
  input_schema: { type: "object", properties: {}, required: [] },
  argv_template: ["watch-render"],
  timeout_seconds: 60,
  read_only: true,
  destructive: false,
  position: 0,
};

const ENV = {
  id: "env-1",
  display_name: "Render box",
  enabled: true,
  base_image: "debian:trixie-slim",
  packages: [],
  python_enabled: false,
  node_enabled: false,
  pip_packages: [],
  npm_packages: [],
  allow_install_scripts: false,
  internet_access: false,
  exec_tool_enabled: false,
  idle_timeout_seconds: 900,
  max_lifetime_seconds: 7200,
  max_instances: 2,
  helper_max_count: 20,
  helper_max_bytes: 65536,
  stream_max_fps: 10,
  stream_max_frame_bytes: 524288,
  tools: [WATCH],
  manifest_tool_names: ["session_start", "session_end", "watch"],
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

function route(env: Record<string, unknown>, patches: Record<string, unknown>[], refuse?: unknown) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/api/admin/system/sandbox-runners")) {
      return Promise.resolve(jsonResponse({ runners: [], implicit_default: null }));
    }
    if (url.endsWith("/api/admin/tools/environments/env-1")) {
      if (method === "PATCH") {
        const body = JSON.parse(String(init?.body));
        patches.push(body);
        if (refuse) return Promise.resolve(jsonResponse({ detail: refuse }, 422));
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

async function openWatch(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: "Show the details of watch" }));
}

describe("Environment live view", () => {
  it("is off by default on a stored tool and the limits show the environment's values", async () => {
    route(ENV, []);
    const user = userEvent.setup();
    renderPage();
    await openWatch(user);
    expect(screen.getByRole("checkbox", { name: "Live view" })).not.toBeChecked();
    expect(
      screen.getByText(/anything running in the same environment can draw into it/)
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Live view: pictures per second")).toHaveValue(10);
    expect(screen.getByLabelText("Live view: largest picture (bytes)")).toHaveValue(524288);
  });

  it("shows a tool that has one in its summary", async () => {
    route({ ...ENV, tools: [{ ...WATCH, live_view: true }] }, []);
    const user = userEvent.setup();
    renderPage();
    await openWatch(user);
    expect(screen.getByRole("checkbox", { name: "Live view" })).toBeChecked();
    expect(screen.getByText(/· live view$/)).toBeInTheDocument();
  });

  it("saves the box and the limits with the environment", async () => {
    const patches: Record<string, unknown>[] = [];
    route(ENV, patches);
    const user = userEvent.setup();
    renderPage();
    await openWatch(user);
    await user.click(screen.getByRole("checkbox", { name: "Live view" }));
    const fps = screen.getByLabelText("Live view: pictures per second");
    await user.clear(fps);
    await user.type(fps, "4");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    const sent = patches[0] as { stream_max_fps: number; tools: { live_view: boolean }[] };
    expect(sent.stream_max_fps).toBe(4);
    expect(sent.tools[0].live_view).toBe(true);
  });

  it("checks a limit's range before asking the server", async () => {
    const patches: Record<string, unknown>[] = [];
    route(ENV, patches);
    const user = userEvent.setup();
    renderPage();
    const fps = await screen.findByLabelText("Live view: pictures per second");
    await user.clear(fps);
    await user.type(fps, "99");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Enter a whole number from 1 to 30.")).toBeInTheDocument();
    expect(patches).toEqual([]);
  });

  it("puts a refused limit under its field", async () => {
    const patches: Record<string, unknown>[] = [];
    route(ENV, patches, {
      code: "stream_max_frame_bytes_out_of_range",
      field: "stream_max_frame_bytes",
      message: "The largest picture must be 16384 to 2097152 bytes.",
    });
    const user = userEvent.setup();
    renderPage();
    const size = await screen.findByLabelText("Live view: largest picture (bytes)");
    await user.clear(size);
    await user.type(size, "20000");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText("The largest picture must be 16384 to 2097152 bytes.")
    ).toBeInTheDocument();
  });
});
