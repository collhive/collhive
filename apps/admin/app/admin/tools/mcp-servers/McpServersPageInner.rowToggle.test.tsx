/**
 * Enable / Disable in the MCP servers list's row menu (native, wrapper and
 * local rows): the label follows the state, Enable calls the enable endpoint
 * at once, a refusal shows on its row, and Disable asks first.
 * Seams: fetch, next/navigation.
 */
import type { McpServerResponse } from "@collhive/types";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { McpServersPageInner } from "./McpServersPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn() }),
  useSearchParams: () => ({ get: () => null }),
  usePathname: () => "/admin/tools/mcp-servers",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function server(over: Partial<McpServerResponse>): McpServerResponse {
  return {
    id: "mcp-1",
    name: "my-server",
    display_name: "My Server",
    base_url: "https://mcp.example.com",
    kind: "native_mcp",
    auth_type: null,
    enabled: true,
    manifest_refreshed_at: null,
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-25T10:00:00Z",
    ...over,
  } as McpServerResponse;
}

let rows: McpServerResponse[];
let refuse: Response | null;

function posted(suffix: string) {
  return fetchStub.mock.calls.filter(
    ([url, init]) =>
      (init as RequestInit | undefined)?.method === "POST" && (url as string).endsWith(suffix)
  );
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    const m = /\/api\/admin\/tools\/mcp-servers\/([^/?]+)\/(enable|disable)$/.exec(url);
    if (m && method === "POST") {
      if (refuse) return Promise.resolve(refuse);
      rows = rows.map((r) => (r.id === m[1] ? { ...r, enabled: m[2] === "enable" } : r));
      return Promise.resolve(jsonResponse(rows.find((r) => r.id === m[1])));
    }
    if (url.endsWith("/api/admin/tools/mcp-servers") && method === "GET") {
      return Promise.resolve(jsonResponse(rows));
    }
    return Promise.resolve(jsonResponse([]));
  });
  return render(
    <AuthProvider>
      <McpServersPageInner />
    </AuthProvider>
  );
}

async function openMenu(name = "My Server") {
  const user = userEvent.setup();
  await screen.findByText(name);
  await user.click(screen.getByRole("button", { name: `Actions for ${name}` }));
  return user;
}

beforeEach(() => {
  fetchStub.mockReset();
  localStorage.clear();
  refuse = null;
  rows = [server({})];
});

describe("MCP servers row menu: Enable / Disable", () => {
  it("native: Disable sits just above Delete", async () => {
    renderPage();
    await openMenu();
    const items = screen.getAllByRole("menuitem").map((i) => i.textContent);
    expect(items.slice(-2)).toEqual(["Disable", "Delete"]);
    expect(screen.getByRole("menuitem", { name: "Disable" })).toHaveAttribute(
      "data-agent-id",
      "btn-disable-mcp-server-mcp-1"
    );
  });

  it("local: the item sits just above Remove; wrapper: it closes the menu", async () => {
    rows = [
      server({ id: "l-1", display_name: "Local one", kind: "local", enabled: false }),
      server({ id: "w-1", display_name: "Wrapper one", kind: "wrapper" }),
    ];
    renderPage();
    const user = await openMenu("Local one");
    expect(
      screen
        .getAllByRole("menuitem")
        .map((i) => i.textContent)
        .slice(-2)
    ).toEqual(["Enable", "Remove"]);
    await user.keyboard("{Escape}");
    await user.click(screen.getByRole("button", { name: "Actions for Wrapper one" }));
    expect(screen.getAllByRole("menuitem").at(-1)).toHaveTextContent("Disable");
  });

  it("Enable calls the enable endpoint at once and the pill updates", async () => {
    rows = [server({ enabled: false })];
    renderPage();
    const user = await openMenu();
    const item = screen.getByRole("menuitem", { name: "Enable" });
    expect(item).toHaveAttribute("data-agent-id", "btn-enable-mcp-server-mcp-1");
    await user.click(item);
    expect(await screen.findByText("Enabled")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(posted("/mcp-1/enable")).toHaveLength(1);
  });

  it("a refused Enable shows the sentence on the row, with no link", async () => {
    rows = [server({ enabled: false })];
    refuse = jsonResponse(
      {
        detail: {
          code: "oauth_client_id_required",
          field: "enabled",
          message: "No OAuth client yet.",
        },
      },
      422
    );
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Enable" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("No OAuth client yet.");
    expect(within(alert).queryByRole("link")).not.toBeInTheDocument();
    expect(screen.getByText("Disabled")).toBeInTheDocument();
  });

  it("a list-shaped 422 shows its first message, not [object Object]", async () => {
    rows = [server({ enabled: false })];
    refuse = jsonResponse({ detail: [{ msg: "Field required", loc: ["body"] }] }, 422);
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Enable" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Field required");
  });

  it("a local server saves through the local edit page's PATCH", async () => {
    rows = [server({ id: "l-1", display_name: "Local one", kind: "local", enabled: false })];
    const base = fetchStub.getMockImplementation();
    renderPage();
    const impl = fetchStub.getMockImplementation();
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      if (/local-mcp-servers\/l-1$/.test(url) && init?.method === "PATCH") {
        rows = rows.map((r) => ({ ...r, enabled: JSON.parse(init.body as string).enabled }));
        return Promise.resolve(jsonResponse({ id: "l-1", enabled: true }));
      }
      return impl?.(url, init) ?? base?.(url, init);
    });
    const user = await openMenu("Local one");
    await user.click(screen.getByRole("menuitem", { name: "Enable" }));
    expect(await screen.findByText("Enabled")).toBeInTheDocument();
    const patch = fetchStub.mock.calls.find(
      ([u, i]) =>
        /local-mcp-servers\/l-1$/.test(u as string) && (i as RequestInit)?.method === "PATCH"
    );
    expect(JSON.parse((patch?.[1] as RequestInit).body as string)).toEqual({ enabled: true });
    expect(posted("/l-1/enable")).toHaveLength(0);
  });

  it("an unknown refusal shows its message without a link", async () => {
    rows = [server({ enabled: false })];
    refuse = jsonResponse({ detail: "Nope" }, 409);
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Enable" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Nope");
    expect(within(alert).queryByRole("link")).not.toBeInTheDocument();
  });

  it("Disable asks first; Cancel does nothing, confirm disables", async () => {
    renderPage();
    const user = await openMenu();
    await user.click(screen.getByRole("menuitem", { name: "Disable" }));
    let dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Disable «My Server»? Employees lose its tools right away.");
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(posted("/disable")).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "Actions for My Server" }));
    await user.click(screen.getByRole("menuitem", { name: "Disable" }));
    dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Disable" }));
    expect(await screen.findByText("Disabled")).toBeInTheDocument();
    expect(posted("/mcp-1/disable")).toHaveLength(1);
  });
});
