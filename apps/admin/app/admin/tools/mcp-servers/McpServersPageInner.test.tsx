/**
 * Sociable tests for McpServersPageInner — the admin MCP Servers page,
 * migrated onto the shared primitives (`PageHeader`/`FilterRow`/
 * `DataTable`/`RowMenu`/`InlinePanel`) and off every form dialog.
 *
 * External seams mocked (and ONLY these): fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Rows render with kind/status/manifest columns and the bare
 *      `data-agent-id={server.id}` (pattern).
 *   2. The kind SegmentedControl filters rows.
 *   3. Native kind: Edit opens an InlinePanel (NativeEditPanel) AND the
 *      separate always-visible Authentication sub-card; Refresh Manifest
 *      calls the endpoint directly (no panel); Test Connection opens a
 *      result panel; Delete opens DeleteMcpServerModal (a real
 *      confirmation — the earlier code had none at all).
 *   4. Local kind: Edit navigates to the route; Remove opens the
 *      unchanged RemoveLocalServerModal.
 *   5. Wrapper kind: Edit wrapper/Test operation/Refresh spec each open
 *      their own InlinePanel; no Delete item.
 *   6. Agent-navigate reload.
 */

import type { LocalMcpServerResponse, McpServerResponse, WrapperResponse } from "@collhive/types";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { McpServersPageInner } from "./McpServersPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const routerPush = vi.hoisted(() => vi.fn());
const router = vi.hoisted(() => ({ push: routerPush }));
const searchParamsGet = vi.hoisted(() => vi.fn(() => null as string | null));
const searchParams = vi.hoisted(() => ({ get: searchParamsGet }));

vi.mock("next/navigation", () => ({
  useRouter: () => router,
  useSearchParams: () => searchParams,
  usePathname: () => "/admin/tools/mcp-servers",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeServer(overrides: Partial<McpServerResponse> = {}): McpServerResponse {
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
    ...overrides,
  } as McpServerResponse;
}

function makeLocalServer(overrides: Partial<LocalMcpServerResponse> = {}): LocalMcpServerResponse {
  return {
    id: "local-1",
    mcp_server_id: "local-1",
    display_name: "My Local Server",
    command: "npx",
    args: ["-y", "@modelcontextprotocol/server-filesystem"],
    env: null,
    declared_manifest: {},
    enabled: true,
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-25T10:00:00Z",
    ...overrides,
  } as LocalMcpServerResponse;
}

function makeWrapper(id: string, overrides: Partial<WrapperResponse> = {}): WrapperResponse {
  return {
    id,
    mcp_server_id: id,
    display_name: "My Wrapper",
    transport: "http",
    base_config: { base_url: "https://api.example.com" },
    token_injection: {},
    auth_type: null,
    operations: [],
    enabled: true,
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-25T10:00:00Z",
    ...overrides,
  } as WrapperResponse;
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <McpServersPageInner />
    </Wrapper>
  );
}

function stubFetch({
  servers = [] as McpServerResponse[],
  localServer = null as LocalMcpServerResponse | null,
  wrapper = null as WrapperResponse | null,
  onDelete,
  onPatchServer,
  onTest,
  onRefresh,
  onRemoveLocal,
  onSetMyCredential,
  onDisconnectMyToken,
}: {
  servers?: McpServerResponse[];
  localServer?: LocalMcpServerResponse | null;
  wrapper?: WrapperResponse | null;
  onDelete?: () => Response;
  onPatchServer?: (id: string) => Response;
  onTest?: () => Response;
  onRefresh?: () => Response;
  onRemoveLocal?: () => Response;
  /** PUT /api/me/tokens/{id}, the admin storing their own credential. */
  onSetMyCredential?: () => Response;
  /** DELETE /api/me/tokens/{id}, the admin removing their own credential. */
  onDisconnectMyToken?: () => Response;
} = {}) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url !== "string") return Promise.resolve(jsonResponse([]));

    if (
      /\/api\/admin\/tools\/local-mcp-servers\/[^/?]+$/.test(url) &&
      method === "GET" &&
      localServer
    ) {
      return Promise.resolve(jsonResponse(localServer));
    }
    if (/\/api\/admin\/tools\/local-mcp-servers\/[^/?]+$/.test(url) && method === "DELETE") {
      return Promise.resolve(onRemoveLocal ? onRemoveLocal() : new Response(null, { status: 204 }));
    }
    if (/\/api\/admin\/tools\/api-wrappers($|\?)/.test(url) && method === "GET") {
      return Promise.resolve(jsonResponse(wrapper ? [wrapper] : []));
    }
    if (/\/api\/admin\/tools\/mcp-servers\/[^/?]+\/test$/.test(url) && method === "POST") {
      return Promise.resolve(
        onTest ? onTest() : jsonResponse({ reachable: true, tool_count: 3, latency_ms: 42 })
      );
    }
    if (/\/api\/admin\/tools\/mcp-servers\/[^/?]+\/refresh$/.test(url) && method === "POST") {
      return Promise.resolve(onRefresh ? onRefresh() : jsonResponse({}));
    }
    if (/\/api\/admin\/tools\/mcp-servers\/[^/?]+$/.test(url) && method === "PATCH") {
      const id = url.split("/mcp-servers/")[1]?.split(/[/?]/)[0];
      return Promise.resolve(
        onPatchServer ? onPatchServer(id) : jsonResponse(servers.find((s) => s.id === id) ?? {})
      );
    }
    if (/\/api\/admin\/tools\/mcp-servers\/[^/?]+$/.test(url) && method === "DELETE") {
      return Promise.resolve(onDelete ? onDelete() : new Response(null, { status: 204 }));
    }
    if (/\/api\/me\/tokens\/[^/?]+$/.test(url) && method === "PUT") {
      return Promise.resolve(
        onSetMyCredential ? onSetMyCredential() : new Response(null, { status: 204 })
      );
    }
    if (/\/api\/me\/tokens\/[^/?]+$/.test(url) && method === "DELETE") {
      return Promise.resolve(
        onDisconnectMyToken ? onDisconnectMyToken() : new Response(null, { status: 204 })
      );
    }
    // covers /api/admin/tools/mcp-servers (list) and unrecognised calls (tenant config etc.)
    return Promise.resolve(jsonResponse(servers));
  });
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  routerPush.mockReset();
  searchParamsGet.mockReset();
  searchParamsGet.mockReturnValue(null);
  localStorage.clear();
});

describe("McpServersPageInner — list", () => {
  it("renders rows with kind/status/manifest columns and the bare data-agent-id", async () => {
    stubFetch({
      servers: [
        makeServer({ id: "n-1", display_name: "Alpha", kind: "native_mcp", enabled: true }),
      ],
    });
    renderPage();

    await screen.findByText("Alpha");
    expect(document.querySelector('[data-agent-id="n-1"]')).toBeInTheDocument();
    const table = within(screen.getByRole("table", { name: "MCP servers" }));
    expect(table.getByText("Native MCP")).toBeInTheDocument();
    expect(table.getByText("Enabled")).toBeInTheDocument();
    expect(table.getByText("Never")).toBeInTheDocument();
  });

  it("shows the empty state with an Add server action", async () => {
    stubFetch({ servers: [] });
    renderPage();
    expect(await screen.findByText(/No servers registered/i)).toBeInTheDocument();
  });

  it("the kind filter narrows the rows", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [
        makeServer({ id: "n-1", display_name: "NativeOne", kind: "native_mcp" }),
        makeServer({ id: "l-1", display_name: "LocalOne", kind: "local", base_url: null }),
      ],
    });
    renderPage();
    await screen.findByText("NativeOne");
    expect(screen.getByText("LocalOne")).toBeInTheDocument();

    await user.click(screen.getByRole("radio", { name: "Local" }));
    await waitFor(() => expect(screen.queryByText("NativeOne")).not.toBeInTheDocument());
    expect(screen.getByText("LocalOne")).toBeInTheDocument();
  });
});

describe("McpServersPageInner — native kind", () => {
  it("Edit opens an InlinePanel (NativeEditPanel) and the always-visible Authentication sub-card", async () => {
    const user = userEvent.setup();
    stubFetch({ servers: [makeServer({ id: "n-1", display_name: "Alpha" })] });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));

    expect(await screen.findByLabelText("Name")).toHaveValue("Alpha");
    expect(screen.getByText("Authentication")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save Auth" })).toBeInTheDocument();
  });

  it("the Authentication card is reachable by forward Tab from inside the Edit panel — never leaks focus back out to the row's own kebab first", async () => {
    const user = userEvent.setup();
    stubFetch({ servers: [makeServer({ id: "n-1", display_name: "Alpha" })] });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));

    const nameInput = await screen.findByLabelText("Name");
    expect(nameInput).toHaveFocus();

    // Tab all the way from Name to the Authentication card's own Type
    // select and Save Auth button, without ever landing back outside
    // the panel (e.g. on the row's kebab trigger) first. A generous
    // upper bound (20 Tabs) — this asserts REACHABILITY, not the exact
    // number of stops.
    let reachedAuthType = false;
    let reachedSaveAuth = false;
    for (let i = 0; i < 20; i++) {
      await user.tab();
      const active = document.activeElement;
      if (active?.id === "auth-type-select") reachedAuthType = true;
      if (active?.textContent === "Save Auth") reachedSaveAuth = true;
      if (reachedAuthType && reachedSaveAuth) break;
    }
    expect(reachedAuthType).toBe(true);
    expect(reachedSaveAuth).toBe(true);
  });

  it("Escape is a no-op once the Edit panel has unsaved changes — Cancel is the way out", async () => {
    const user = userEvent.setup();
    stubFetch({ servers: [makeServer({ id: "n-1", display_name: "Alpha" })] });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));

    const nameInput = await screen.findByLabelText("Name");
    await user.type(nameInput, "X");

    await user.keyboard("{Escape}");
    // Still open, still showing the typed value — Escape did nothing.
    expect(screen.getByLabelText("Name")).toHaveValue("AlphaX");

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
  });

  it("Escape still closes the Edit panel when nothing has been typed", async () => {
    const user = userEvent.setup();
    stubFetch({ servers: [makeServer({ id: "n-1", display_name: "Alpha" })] });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    await screen.findByLabelText("Name");

    await user.keyboard("{Escape}");
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
  });

  it("switching from Edit to Test Connection on the SAME row re-runs the focus trap's mount effect (key={activePanel.kind} on every panel kind, not just the three async ones)", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [makeServer({ id: "n-1", display_name: "Alpha" })],
      onTest: () => jsonResponse({ reachable: true, tool_count: 1, latency_ms: 5 }),
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));
    expect(await screen.findByLabelText("Name")).toHaveFocus();

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

    // The Edit panel's own content (Name) is gone — this is a genuinely
    // DIFFERENT panel, not the same InlinePanel instance with new props.
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
    await screen.findByText(/Reachable/i);
    // The mount effect reran for the NEW panel and landed focus inside
    // it (its own Close — Test Connection's content, a result badge, has
    // nothing focusable of its own) — NOT left behind on the row's
    // kebab trigger, which is what "the effect never reran" looks like.
    expect(screen.getByRole("button", { name: "Close" })).toHaveFocus();
  });

  it("Refresh Manifest calls the endpoint directly, without opening a panel", async () => {
    const user = userEvent.setup();
    let refreshed = false;
    stubFetch({
      servers: [makeServer({ id: "n-1", display_name: "Alpha", manifest_refreshed_at: null })],
      onRefresh: () => {
        refreshed = true;
        return jsonResponse({});
      },
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Refresh Manifest" }));

    await waitFor(() => expect(refreshed).toBe(true));
    expect(await screen.findByText("Refreshed just now")).toBeInTheDocument();
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
  });

  // A refresh that removed tools still in use says so.
  const REMOVED_IN_USE = {
    tool_count: 1,
    manifest_refreshed_at: "2026-09-30T10:00:00Z",
    reclassified_count: 0,
    removed_tools_in_use: [
      {
        mcp_tool: "create_ticket",
        skills: [
          { skill_id: "s-1", display_name: "Ticket Triage" },
          { skill_id: "s-2", display_name: "Escalations" },
        ],
        profiles: [],
      },
      {
        mcp_tool: "delete_ticket",
        skills: [],
        profiles: [{ profile_id: "p-1", name: "Contractors", effect: "deny" }],
      },
    ],
  };

  async function refreshAlpha(refreshBody: unknown) {
    const user = userEvent.setup();
    stubFetch({
      servers: [makeServer({ id: "n-1", display_name: "Alpha" })],
      onRefresh: () => jsonResponse(refreshBody),
    });
    renderPage();
    await screen.findByText("Alpha");
    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Refresh Manifest" }));
    await screen.findByText("Refreshed just now");
    return user;
  }

  it("after Refresh Manifest, names each removed tool in use and what uses it, under that row", async () => {
    await refreshAlpha(REMOVED_IN_USE);

    const warning = document.querySelector('[data-agent-id="removed-tools-warning-n-1"]');
    expect(warning).toBeInTheDocument();
    const w = within(warning as HTMLElement);
    expect(w.getByText("The refresh removed 2 tools that are still in use")).toBeInTheDocument();
    const items = w.getAllByRole("listitem").map((li) => li.textContent);
    expect(items).toEqual([
      "create_ticket: used by skills Ticket Triage, Escalations",
      "delete_ticket: used by security profile Contractors (deny)",
    ]);
    // An inline status under the row — not a modal.
    expect(warning).toHaveAttribute("role", "status");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("shows no warning when the refresh removed nothing in use", async () => {
    await refreshAlpha({ ...REMOVED_IN_USE, removed_tools_in_use: [] });

    expect(
      document.querySelector('[data-agent-id="removed-tools-warning-n-1"]')
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/still in use/)).not.toBeInTheDocument();
  });

  it("the server's next refresh replaces the warning, and an empty report removes it", async () => {
    const user = userEvent.setup();
    const reports = [
      REMOVED_IN_USE,
      {
        ...REMOVED_IN_USE,
        removed_tools_in_use: [
          {
            mcp_tool: "close_ticket",
            skills: [{ skill_id: "s-3", display_name: "Closer" }],
            profiles: [],
          },
        ],
      },
      { ...REMOVED_IN_USE, removed_tools_in_use: [] },
    ];
    let call = 0;
    stubFetch({
      servers: [makeServer({ id: "n-1", display_name: "Alpha" })],
      onRefresh: () => jsonResponse(reports[call++]),
    });
    renderPage();
    await screen.findByText("Alpha");
    const warningItems = () => {
      const el = document.querySelector('[data-agent-id="removed-tools-warning-n-1"]');
      return el
        ? within(el as HTMLElement)
            .getAllByRole("listitem")
            .map((li) => li.textContent)
        : null;
    };
    async function refresh(expectedCalls: number) {
      await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
      await user.click(screen.getByRole("menuitem", { name: "Refresh Manifest" }));
      await waitFor(() => expect(call).toBe(expectedCalls));
    }

    await refresh(1);
    await waitFor(() => expect(warningItems()).toHaveLength(2));

    await refresh(2);
    await waitFor(() => expect(warningItems()).toEqual(["close_ticket: used by skill Closer"]));

    await refresh(3);
    await waitFor(() => expect(warningItems()).toBeNull());
  });

  it("Dismiss removes the warning", async () => {
    const user = await refreshAlpha(REMOVED_IN_USE);
    expect(await screen.findByText(/still in use/)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Dismiss" }));

    expect(screen.queryByText(/still in use/)).not.toBeInTheDocument();
    expect(screen.getByText("Alpha")).toBeInTheDocument();
  });

  it("Test Connection opens a result panel", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [makeServer({ id: "n-1", display_name: "Alpha" })],
      onTest: () => jsonResponse({ reachable: true, tool_count: 5, latency_ms: 12 }),
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

    expect(await screen.findByText(/Reachable/i)).toBeInTheDocument();
  });

  it("Test Connection never shows the own-credential affordance for a plain (non per_user, or shared-key) server", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [makeServer({ id: "n-1", display_name: "Alpha" })],
      onTest: () => jsonResponse({ reachable: true, tool_count: 5, latency_ms: 12 }),
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

    await screen.findByText(/Reachable/i);
    expect(screen.queryByText("Using your own stored credential.")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();
  });

  it(
    "needs_admin_credential -> inline CredentialForm -> storing re-tests and shows " +
      "Replace/Remove -> removing goes back to needing a credential",
    async () => {
      const user = userEvent.setup();
      let hasCredential = false;
      stubFetch({
        servers: [
          makeServer({
            id: "n-1",
            display_name: "Alpha",
            auth_type: "static_api_key",
            credential_scope: "per_user",
            credential_scheme: "bearer",
            has_static_api_key: false,
          }),
        ],
        onTest: () =>
          hasCredential
            ? jsonResponse({
                reachable: true,
                tool_count: 1,
                latency_ms: 3,
                needs_admin_credential: false,
              })
            : jsonResponse({
                reachable: false,
                error: "'Alpha' uses a per-user credential — store your own credential",
                needs_admin_credential: true,
              }),
        onSetMyCredential: () => {
          hasCredential = true;
          return new Response(null, { status: 204 });
        },
        onDisconnectMyToken: () => {
          hasCredential = false;
          return new Response(null, { status: 204 });
        },
      });
      renderPage();
      await screen.findByText("Alpha");

      await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
      await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

      await screen.findByText(/store your own credential/i);
      const credentialInput = await screen.findByLabelText("Credential");
      await user.type(credentialInput, "my-own-key");
      await user.click(screen.getByRole("button", { name: "Connect" }));

      // Success re-ran the test — reachable, form gone, Replace/Remove shown instead.
      await screen.findByText(/Reachable/i);
      expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();
      expect(await screen.findByText("Using your own stored credential.")).toBeInTheDocument();

      await user.click(screen.getByRole("button", { name: "Remove my credential" }));

      // Removing re-ran the test too — back to needing a credential.
      await screen.findByLabelText("Credential");
    }
  );

  it("never shows the own-credential affordance for an OAuth server, even if credential_scope is stuck at per_user", async () => {
    // credential_scope carries no CHECK tying it to auth_type=static_api_key
    // — a server that was switched away from static_api_key (or was always
    // created this way via a direct API call) can have this exact stale
    // combination. Before the fix, this rendered "Replace / Remove my
    // credential" for an OAuth server, and Remove deleted the admin's REAL
    // OAuth token via DELETE /api/me/tokens/{id} (no auth_type guard there).
    const user = userEvent.setup();
    stubFetch({
      servers: [
        makeServer({
          id: "n-1",
          display_name: "Alpha",
          auth_type: "oauth",
          credential_scope: "per_user",
          has_static_api_key: false,
        }),
      ],
      onTest: () => jsonResponse({ reachable: true, tool_count: 2, latency_ms: 5 }),
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

    await screen.findByText(/Reachable/i);
    expect(screen.queryByText("Using your own stored credential.")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove my credential" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();
  });

  it("shows the own-credential affordance for a per_user server even when its row still holds a shared key — the backend never uses that key", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [
        makeServer({
          id: "n-1",
          display_name: "Alpha",
          auth_type: "static_api_key",
          credential_scope: "per_user",
          has_static_api_key: true,
        }),
      ],
      onTest: () => jsonResponse({ reachable: true, tool_count: 2, latency_ms: 5 }),
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

    // Reachable on a per_user server can only mean the admin's own
    // credential was used (resolve_admin_auth_headers ignores a stored key).
    await screen.findByText(/Reachable/i);
    expect(screen.getByText("Using your own stored credential.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove my credential" })).toBeInTheDocument();
  });

  it("Replace my credential reopens the form, submits, and re-tests", async () => {
    const user = userEvent.setup();
    let stored = "";
    stubFetch({
      servers: [
        makeServer({
          id: "n-1",
          display_name: "Alpha",
          auth_type: "static_api_key",
          credential_scope: "per_user",
          credential_scheme: "bearer",
          has_static_api_key: false,
        }),
      ],
      onTest: () =>
        stored
          ? jsonResponse({
              reachable: true,
              tool_count: 1,
              latency_ms: 2,
              needs_admin_credential: false,
            })
          : jsonResponse({
              reachable: false,
              error: "needs credential",
              needs_admin_credential: true,
            }),
      onSetMyCredential: () => {
        stored = "set";
        return new Response(null, { status: 204 });
      },
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

    const firstInput = await screen.findByLabelText("Credential");
    await user.type(firstInput, "first-key");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    await screen.findByText("Using your own stored credential.");

    await user.click(screen.getByRole("button", { name: "Replace my credential" }));
    const replaceInput = await screen.findByLabelText("Credential");
    await user.type(replaceInput, "second-key");
    await user.click(screen.getByRole("button", { name: "Connect" }));

    // Success closed the Replace form and re-ran the test.
    await screen.findByText("Using your own stored credential.");
    expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();
  });

  it("Dismiss closes the inline CredentialForm and clears the field; a fresh Test Connection reopens it", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [
        makeServer({
          id: "n-1",
          display_name: "Alpha",
          auth_type: "static_api_key",
          credential_scope: "per_user",
          credential_scheme: "bearer",
          has_static_api_key: false,
        }),
      ],
      onTest: () =>
        jsonResponse({
          reachable: false,
          error: "needs credential",
          needs_admin_credential: true,
        }),
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

    const credentialInput = await screen.findByLabelText("Credential");
    await user.type(credentialInput, "typed-but-not-submitted");
    await user.click(screen.getByRole("button", { name: "Dismiss" }));

    expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();

    // Re-running Test Connection reopens it, with a BLANK field — never the
    // previously-typed value (Dismiss must actually unmount the form, not
    // just hide it).
    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

    const reopened = await screen.findByLabelText("Credential");
    expect(reopened).toHaveValue("");
  });

  it("a stored-but-wrong credential still offers Replace/Remove, not nothing", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [
        makeServer({
          id: "n-1",
          display_name: "Alpha",
          auth_type: "static_api_key",
          credential_scope: "per_user",
          credential_scheme: "bearer",
          has_static_api_key: false,
        }),
      ],
      onTest: () =>
        jsonResponse({
          reachable: false,
          error: "Manifest fetch failed: HTTP 401",
          needs_admin_credential: false,
        }),
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

    await screen.findByText(/401/);
    // Not the "needs credential" form — a credential IS stored, it's just wrong.
    expect(screen.queryByLabelText("Credential")).not.toBeInTheDocument();
    expect(await screen.findByText("Your stored credential didn't work.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Replace my credential" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove my credential" })).toBeInTheDocument();
  });

  it("a non-auth failure (e.g. a timeout) with a stored credential says so generically, never blaming the credential", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [
        makeServer({
          id: "n-1",
          display_name: "Alpha",
          auth_type: "static_api_key",
          credential_scope: "per_user",
          credential_scheme: "bearer",
          has_static_api_key: false,
        }),
      ],
      onTest: () =>
        jsonResponse({
          reachable: false,
          error: "Connection timed out after 10s",
          needs_admin_credential: false,
        }),
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Test Connection" }));

    await screen.findByText(/timed out/);
    expect(await screen.findByText("Test connection failed.")).toBeInTheDocument();
    expect(screen.queryByText("Your stored credential didn't work.")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Replace my credential" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove my credential" })).toBeInTheDocument();
  });

  it("Delete opens DeleteMcpServerModal — a real confirmation, not an unconfirmed direct call", async () => {
    const user = userEvent.setup();
    let deleteCalled = false;
    stubFetch({
      servers: [makeServer({ id: "n-1", display_name: "Alpha" })],
      onDelete: () => {
        deleteCalled = true;
        return new Response(null, { status: 204 });
      },
    });
    renderPage();
    await screen.findByText("Alpha");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));

    const dialog = await screen.findByRole("dialog");
    // Not yet deleted just from opening the confirm.
    expect(deleteCalled).toBe(false);
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(deleteCalled).toBe(true));
    await waitFor(() => expect(screen.queryByText("Alpha")).not.toBeInTheDocument());
  });
});

describe("McpServersPageInner — local kind", () => {
  it("Edit navigates to the local-server-edit route", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [
        makeServer({ id: "local-1", display_name: "MyLocal", kind: "local", base_url: null }),
      ],
    });
    renderPage();
    await screen.findByText("MyLocal");

    await user.click(screen.getByRole("button", { name: "Actions for MyLocal" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit" }));

    expect(routerPush).toHaveBeenCalledWith("/admin/tools/mcp-servers/local/local-1/edit");
  });

  it("lists no environment or built-in row — they have their own tabs — and keeps native, wrapper and local", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [
        makeServer({ id: "env-1", display_name: "Sandbox", kind: "environment", base_url: null }),
        makeServer({ id: "bi-1", display_name: "Built-in tools", kind: "builtin", base_url: null }),
        makeServer({ id: "sv-1", display_name: "CloudFiles", kind: "service", base_url: null }),
        makeServer({ id: "n-1", display_name: "NativeOne", kind: "native_mcp" }),
        makeServer({ id: "w-1", display_name: "WrapperOne", kind: "wrapper" }),
        makeServer({ id: "l-1", display_name: "LocalOne", kind: "local", base_url: null }),
      ],
    });
    renderPage();
    await screen.findByText("NativeOne");
    expect(screen.getByText("WrapperOne")).toBeInTheDocument();
    expect(screen.getByText("LocalOne")).toBeInTheDocument();
    expect(screen.queryByText("Sandbox")).not.toBeInTheDocument();
    expect(screen.queryByText("Built-in tools")).not.toBeInTheDocument();
    // A service is edited through its own API, never here.
    expect(screen.queryByText("CloudFiles")).not.toBeInTheDocument();
    expect(screen.queryByText("sandbox environment")).not.toBeInTheDocument();
    expect(screen.queryByText("ships with the product")).not.toBeInTheDocument();

    // The kind filter no longer offers them.
    expect(screen.queryByRole("radio", { name: "Environment" })).not.toBeInTheDocument();
    expect(screen.queryByRole("radio", { name: "Built-in" })).not.toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "Local" })).toBeInTheDocument();
    await user.click(screen.getByRole("radio", { name: "All" }));
    expect(screen.getAllByRole("row")).toHaveLength(1 + 3); // header + three rows
  });

  it("Remove opens the unchanged RemoveLocalServerModal", async () => {
    const user = userEvent.setup();
    let removeCalled = false;
    const localDetail = makeLocalServer({ id: "local-1", display_name: "MyLocal" });
    stubFetch({
      servers: [
        makeServer({ id: "local-1", display_name: "MyLocal", kind: "local", base_url: null }),
      ],
      localServer: localDetail,
      onRemoveLocal: () => {
        removeCalled = true;
        return new Response(null, { status: 204 });
      },
    });
    renderPage();
    await screen.findByText("MyLocal");

    await user.click(screen.getByRole("button", { name: "Actions for MyLocal" }));
    await user.click(screen.getByRole("menuitem", { name: "Remove" }));

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/Remove Local MCP Server/i)).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Remove" }));

    await waitFor(() => expect(removeCalled).toBe(true));
  });
});

describe("McpServersPageInner — wrapper kind", () => {
  it("Edit wrapper opens an InlinePanel with the wrapper's form", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [makeServer({ id: "wrap-1", display_name: "MyWrapper", kind: "wrapper" })],
      wrapper: makeWrapper("wrap-1"),
    });
    renderPage();
    await screen.findByText("MyWrapper");

    await user.click(screen.getByRole("button", { name: "Actions for MyWrapper" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit wrapper" }));

    expect(await screen.findByText(/Edit — My Wrapper/i)).toBeInTheDocument();
    // No delete item on a wrapper row.
    expect(screen.queryByRole("menuitem", { name: "Delete" })).not.toBeInTheDocument();
  });

  it("Test operation opens an InlinePanel with the operation picker/test body", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [makeServer({ id: "wrap-1", display_name: "MyWrapper", kind: "wrapper" })],
      wrapper: makeWrapper("wrap-1", {
        operations: [
          {
            name: "list_issues",
            description: "",
            method: "GET",
            path: "/issues",
            parameters: [],
            response_shape: null,
            enabled: true,
          },
        ],
      }),
    });
    renderPage();
    await screen.findByText("MyWrapper");

    await user.click(screen.getByRole("button", { name: "Actions for MyWrapper" }));
    await user.click(screen.getByRole("menuitem", { name: "Test operation" }));

    expect(await screen.findByText(/This operation takes no parameters/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Run test" })).toBeInTheDocument();
  });

  it("Refresh spec opens an InlinePanel; with no spec_url it says so instead of offering a diff", async () => {
    const user = userEvent.setup();
    stubFetch({
      servers: [makeServer({ id: "wrap-1", display_name: "MyWrapper", kind: "wrapper" })],
      wrapper: makeWrapper("wrap-1"),
    });
    renderPage();
    await screen.findByText("MyWrapper");

    await user.click(screen.getByRole("button", { name: "Actions for MyWrapper" }));
    await user.click(screen.getByRole("menuitem", { name: "Refresh spec" }));

    expect(await screen.findByText(/no spec URL configured/i)).toBeInTheDocument();
  });
});

// ── Agent navigation refresh ─────────────────────────────────────

function mcpServersGetCount(): number {
  return fetchStub.mock.calls.filter(
    ([url, init]: [string, RequestInit?]) =>
      typeof url === "string" &&
      url.includes("/api/admin/tools/mcp-servers") &&
      !/\/api\/admin\/tools\/mcp-servers\/[^/?]+/.test(url) &&
      (init?.method ?? "GET").toUpperCase() === "GET"
  ).length;
}

async function quiescentMcpServersGetCount(): Promise<number> {
  let count = mcpServersGetCount();
  let stableTicks = 0;
  const maxTicks = 100;
  for (let tick = 0; tick < maxTicks && stableTicks < 3; tick++) {
    // eslint-disable-next-line no-await-in-loop
    await act(async () => {
      await new Promise((r) => setTimeout(r, 10));
    });
    const next = mcpServersGetCount();
    if (next === count) {
      stableTicks++;
    } else {
      count = next;
      stableTicks = 0;
    }
  }
  return count;
}

describe("McpServersPageInner — agent navigation refresh", () => {
  it("reloads the server list when the assistant navigates to this route", async () => {
    stubFetch({ servers: [makeServer({ display_name: "Alpha" })] });
    renderPage();
    await screen.findAllByText("Alpha");
    const before = await quiescentMcpServersGetCount();

    stubFetch({
      servers: [
        makeServer({ display_name: "Alpha" }),
        makeServer({ id: "mcp-2", display_name: "Freshly Added" }),
      ],
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/tools/mcp-servers" } })
      );
    });

    expect(await screen.findByText("Freshly Added")).toBeTruthy();
    expect(mcpServersGetCount()).toBeGreaterThan(before);
  });

  it("ignores a navigation to a different route", async () => {
    stubFetch({ servers: [makeServer({ display_name: "Alpha" })] });
    renderPage();
    await screen.findAllByText("Alpha");
    const before = await quiescentMcpServersGetCount();

    stubFetch({
      servers: [
        makeServer({ display_name: "Alpha" }),
        makeServer({ id: "mcp-2", display_name: "Freshly Added" }),
      ],
    });
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/providers" } })
      );
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(mcpServersGetCount()).toBe(before);
    expect(screen.queryByText("Freshly Added")).toBeNull();
  });
});

describe("McpServersPageInner — deep link (?server=)", () => {
  it("auto-opens the Edit wrapper panel for a wrapper-kind deep link", async () => {
    searchParamsGet.mockImplementation((key: string) => (key === "server" ? "wrap-1" : null));
    stubFetch({
      servers: [makeServer({ id: "wrap-1", display_name: "MyWrapper", kind: "wrapper" })],
      wrapper: makeWrapper("wrap-1"),
    });
    renderPage();

    expect(await screen.findByText(/Edit — My Wrapper/i)).toBeInTheDocument();
  });

  // "Add server" registers a native server with no auth and
  // redirects here with ?server=<id>; the Edit panel (and its
  // Authentication section) must be what the admin sees next.
  it("opens the native Edit panel, with its Authentication section, for a native_mcp deep link", async () => {
    searchParamsGet.mockImplementation((key: string) => (key === "server" ? "n-1" : null));
    stubFetch({
      servers: [
        makeServer({ id: "n-1", display_name: "Alpha" }),
        makeServer({ id: "n-2", display_name: "Beta" }),
      ],
    });
    renderPage();

    expect(await screen.findByLabelText("Name")).toHaveValue("Alpha");
    expect(screen.getByText("Edit MCP Server")).toBeInTheDocument();
    expect(screen.getByText("Authentication")).toBeInTheDocument();
    expect(screen.getByLabelText("Type")).toHaveValue("none");
  });

  it("does not open any panel for a local deep link — only the row's menu trigger is focused", async () => {
    searchParamsGet.mockImplementation((key: string) => (key === "server" ? "l-1" : null));
    stubFetch({
      servers: [makeServer({ id: "l-1", display_name: "LocalOne", kind: "local", base_url: null })],
    });
    renderPage();

    const trigger = await screen.findByRole("button", { name: "Actions for LocalOne" });
    await waitFor(() => expect(trigger).toHaveFocus());
    expect(screen.queryByText("Edit MCP Server")).not.toBeInTheDocument();
    expect(screen.queryByText("Authentication")).not.toBeInTheDocument();
  });
});

describe("McpServersPageInner — Auth column labels", () => {
  it("labels the closed set, shows NULL and none as a dash, and falls back to the raw value", async () => {
    stubFetch({
      servers: [
        makeServer({ id: "a-null", display_name: "NullAuth", auth_type: null }),
        makeServer({ id: "a-none", display_name: "NoneAuth", auth_type: "none" }),
        makeServer({ id: "a-oauth", display_name: "OauthAuth", auth_type: "oauth" }),
        makeServer({ id: "a-key", display_name: "KeyAuth", auth_type: "static_api_key" }),
        makeServer({ id: "a-raw", display_name: "RawAuth", auth_type: "bearer" }),
      ],
    });
    renderPage();
    await screen.findByText("NullAuth");

    const table = within(screen.getByRole("table", { name: "MCP servers" }));
    function authCell(name: string): string {
      const row = table.getByText(name).closest("tr");
      if (!row) throw new Error(`no row for ${name}`);
      const headers = table.getAllByRole("columnheader").map((h) => h.textContent);
      return row.querySelectorAll("td")[headers.indexOf("Auth")]?.textContent ?? "";
    }
    expect(authCell("NullAuth")).toBe("—");
    expect(authCell("NoneAuth")).toBe("—");
    expect(authCell("OauthAuth")).toBe("OAuth 2.0");
    expect(authCell("KeyAuth")).toBe("API Key");
    // Legacy spellings are no longer mapped; a value outside the set is
    // shown as stored rather than hidden.
    expect(authCell("RawAuth")).toBe("bearer");
  });
});
