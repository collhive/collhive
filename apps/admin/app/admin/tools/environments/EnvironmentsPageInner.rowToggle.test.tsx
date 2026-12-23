/**
 * Enable / Disable in the Environments list's row menu: the label follows the
 * state, Enable calls the edit page's save (PATCH) at once, a refusal shows on
 * its row with a link to the environment, and Disable asks first.
 * Seams: fetch, next/navigation.
 */
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { EnvironmentsPageInner } from "./EnvironmentsPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/admin/tools/environments",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function env(enabled: boolean) {
  return {
    id: "env-1",
    name: "py",
    display_name: "Python sandbox",
    enabled,
    base_image: "python:3.12-slim",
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
    max_instances: 3,
    helper_max_count: 20,
    helper_max_bytes: 65536,
    tools: [],
    manifest_tool_names: [],
    image_hash: "h1",
    image_status: "ready",
    latest_build: null,
    definition_fingerprint: "f1",
    test_status: "passed",
    latest_test: null,
    created_at: "2026-10-13T00:00:00Z",
    updated_at: "2026-10-13T00:00:00Z",
  };
}

let enabled: boolean;
let refuse: Response | null;

function patches() {
  return fetchStub.mock.calls
    .filter(([, init]) => (init as RequestInit | undefined)?.method === "PATCH")
    .map(([, init]) => JSON.parse((init as RequestInit).body as string));
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/api/admin/tools/environments") && method === "GET") {
      return Promise.resolve(jsonResponse([env(enabled)]));
    }
    if (url.endsWith("/api/admin/tools/environments/env-1") && method === "PATCH") {
      if (refuse) return Promise.resolve(refuse);
      enabled = JSON.parse(init?.body as string).enabled;
      return Promise.resolve(jsonResponse(env(enabled)));
    }
    return Promise.resolve(jsonResponse({}));
  });
  return render(
    <AuthProvider>
      <EnvironmentsPageInner />
    </AuthProvider>
  );
}

async function openMenu() {
  const user = userEvent.setup();
  await screen.findByRole("link", { name: "Python sandbox" });
  await user.click(screen.getByRole("button", { name: "Actions for Python sandbox" }));
  return user;
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
  enabled = true;
  refuse = null;
});

describe("Environments row menu: Enable / Disable", () => {
  it("offers Disable on an enabled row, above Delete", async () => {
    renderPage();
    await openMenu();
    expect(screen.getAllByRole("menuitem").map((i) => i.textContent)).toEqual([
      "Edit",
      "View tools",
      "Disable",
      "Delete",
    ]);
    expect(screen.getByRole("menuitem", { name: "Disable" })).toHaveAttribute(
      "data-agent-id",
      "btn-disable-environment-env-1"
    );
  });

  it("Enable saves {enabled: true} at once and the pill updates", async () => {
    enabled = false;
    renderPage();
    const user = await openMenu();
    const item = screen.getByRole("menuitem", { name: "Enable" });
    expect(item).toHaveAttribute("data-agent-id", "btn-enable-environment-env-1");
    await user.click(item);
    expect(await screen.findByText("Enabled")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(patches()).toEqual([{ enabled: true }]);
  });

  it("a refused Enable shows on the row with a link to the environment", async () => {
    enabled = false;
    refuse = jsonResponse(
      {
        detail: { code: "base_image_invalid", field: "base_image", message: "Enter a base image." },
      },
      422
    );
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Enable" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Enter a base image.");
    expect(within(alert).getByRole("link", { name: "Open the environment" })).toHaveAttribute(
      "href",
      "/admin/tools/environments/env-1"
    );
    expect(screen.getByText("Disabled")).toBeInTheDocument();
  });

  it("an unknown refusal shows its message without a link", async () => {
    enabled = false;
    refuse = jsonResponse({ detail: "Something odd" }, 409);
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Enable" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Something odd");
    expect(within(alert).queryByRole("link")).not.toBeInTheDocument();
  });

  it("Disable asks first; Cancel does nothing, confirm disables", async () => {
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Disable" }));
    let dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Disable «Python sandbox»? Employees lose its tools right away."
    );
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(patches()).toEqual([]);

    await user.click(screen.getByRole("button", { name: "Actions for Python sandbox" }));
    await user.click(screen.getByRole("menuitem", { name: "Disable" }));
    dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Disable" }));
    expect(await screen.findByText("Disabled")).toBeInTheDocument();
    expect(patches()).toEqual([{ enabled: false }]);
  });
});
