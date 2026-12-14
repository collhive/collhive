/**
 * Sociable tests for a user's "Tools not asked about" panel on the admin Users page.
 *
 * Cluster: UsersPageInner -> UserToolAskGrantsPanel -> useClient (real) -> fetch (seam, URL-routed).
 *
 * Behaviour verified: the panel lists the grants with tool and server display name, mutes the ones
 * not in force and says why (profile / admin Ask), shows an empty state, confirms before a revoke,
 * and after a failed revoke shows the error and re-reads the list.
 */
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { UsersPageInner } from "./UsersPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/admin/users",
  useSearchParams: () => ({ get: () => null }),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const USER = {
  id: "user-1",
  email: "jordan@company.com",
  display_name: "Jordan Rivera",
  role: "user",
  auth_source: "local",
  active: true,
  is_bootstrap_admin: false,
  created_at: "2026-08-31T00:00:00Z",
  last_login_at: null,
  last_seen_at: null,
  is_last_admin: false,
  debug_enabled: false,
  usage: { model: false, tokens: false, cost: false },
  month_tokens: 0,
  month_cost_usd: "0",
  month_cost_partial: false,
};

function grant(id: string, tool: string, over: Record<string, unknown> = {}) {
  return {
    id,
    mcp_server_id: "srv-1",
    server_name: "Files",
    mcp_tool: tool,
    created_at: "2026-11-23T00:00:00Z",
    active: true,
    inactive_reason: null,
    ...over,
  };
}

const state = { grants: [] as unknown[], deleteStatus: 204, listStatus: 200 };

function routeFetch() {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.includes("/api/tenant/config")) {
      return Promise.resolve(
        json({
          tenant_name: "Test",
          app_display_name: "Test",
          detailed_view_mode: "default_off",
          dev_auth_enabled: false,
          auth_sources: "local",
          oidc: null,
        })
      );
    }
    if (url.includes("/api/me")) {
      return Promise.resolve(
        json({ id: "admin-1", email: "a@b.c", display_name: "A", active: true, role: "admin" })
      );
    }
    if (/\/api\/admin\/users\?/.test(url)) {
      return Promise.resolve(json({ items: [USER], total: 1 }));
    }
    const del = url.match(/\/tool-ask-grants\/([^/]+)$/);
    if (del && method === "DELETE") {
      if (state.deleteStatus !== 204) {
        return Promise.resolve(json({ detail: "Grant not found" }, state.deleteStatus));
      }
      state.grants = state.grants.filter((g) => (g as { id: string }).id !== del[1]);
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    if (/\/tool-ask-grants$/.test(url)) {
      return state.listStatus === 200
        ? Promise.resolve(json(state.grants))
        : Promise.resolve(json({ detail: "boom" }, state.listStatus));
    }
    return Promise.resolve(json([]));
  });
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <UsersPageInner />
    </AuthProvider>
  );
}

async function openPanel(user: ReturnType<typeof userEvent.setup>) {
  await screen.findByText("Jordan Rivera");
  await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
  await user.click(screen.getByRole("menuitem", { name: "Tools not asked about" }));
  return await screen.findByRole("region", { name: "Tools Jordan Rivera isn't asked about" });
}

function listCalls() {
  return fetchStub.mock.calls.filter(
    ([u, i]) =>
      /\/tool-ask-grants$/.test(String(u)) &&
      ((i as RequestInit | undefined)?.method ?? "GET").toUpperCase() === "GET"
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  localStorage.clear();
  state.grants = [];
  state.deleteStatus = 204;
  state.listStatus = 200;
});

describe("UsersPageInner - Tools not asked about", () => {
  it("shows the empty state", async () => {
    const user = userEvent.setup();
    routeFetch();
    renderPage();
    const panel = await openPanel(user);
    expect(await within(panel).findByText(/has not chosen/)).toBeInTheDocument();
  });

  it("a failed first load shows the error and NOT the empty state", async () => {
    const user = userEvent.setup();
    state.listStatus = 500;
    routeFetch();
    renderPage();
    const panel = await openPanel(user);
    expect(await within(panel).findByRole("alert")).toHaveTextContent("boom");
    expect(within(panel).queryByText(/has not chosen/)).not.toBeInTheDocument();
    expect(within(panel).queryByRole("list")).not.toBeInTheDocument();
  });

  it("lists each grant with its server name and mutes the ones not in force, saying why", async () => {
    const user = userEvent.setup();
    state.grants = [
      grant("g1", "write_file"),
      grant("g2", "exec", { active: false, inactive_reason: "profile" }),
      grant("g3", "delete_file", { active: false, inactive_reason: "admin_ask" }),
    ];
    routeFetch();
    renderPage();
    const panel = await openPanel(user);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    const items = await within(panel).findAllByRole("listitem");
    expect(items).toHaveLength(3);
    expect(items[0]).toHaveTextContent("write_file on Files");
    expect(items[0]).toHaveAttribute("data-active", "true");
    expect(within(items[0]).queryByText("Not in force")).not.toBeInTheDocument();
    expect(items[1]).toHaveAttribute("data-active", "false");
    expect(items[1]).toHaveTextContent("security profile forbids");
    expect(items[2]).toHaveTextContent("An admin set this tool to Ask");
  });

  it("confirms, DELETEs, and the grant is gone", async () => {
    const user = userEvent.setup();
    state.grants = [grant("g1", "write_file"), grant("g2", "exec")];
    routeFetch();
    renderPage();
    const panel = await openPanel(user);
    await user.click(
      await within(panel).findByRole("button", { name: "Revoke write_file on Files" })
    );
    const dialog = await screen.findByRole("dialog");
    expect(
      fetchStub.mock.calls.some(([, i]) => (i as RequestInit | undefined)?.method === "DELETE")
    ).toBe(false);
    await user.click(within(dialog).getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(within(panel).queryByText(/write_file/)).not.toBeInTheDocument());
    expect(within(panel).getByText(/exec/)).toBeInTheDocument();
    expect(
      fetchStub.mock.calls.some(
        ([u, i]) =>
          String(u).endsWith("/api/admin/users/user-1/tool-ask-grants/g1") &&
          (i as RequestInit).method === "DELETE"
      )
    ).toBe(true);
  });

  it("a failed revoke shows the error and re-reads the list", async () => {
    const user = userEvent.setup();
    state.grants = [grant("g1", "write_file")];
    state.deleteStatus = 404;
    routeFetch();
    renderPage();
    const panel = await openPanel(user);
    await within(panel).findByText(/write_file/);
    const before = listCalls().length;
    await user.click(within(panel).getByRole("button", { name: "Revoke write_file on Files" }));
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Revoke" })
    );
    expect(await within(panel).findByRole("alert")).toHaveTextContent("Grant not found");
    await waitFor(() => expect(listCalls().length).toBe(before + 1));
  });
});
