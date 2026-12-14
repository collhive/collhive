/**
 * Sociable tests for the MCP Servers page's "View tools" panel and the
 * Manifest column's tool count.
 *
 * External seams mocked (and ONLY these): fetch (URL-routed), next/
 * navigation, and the clipboard (userEvent's own stub, spied).
 *
 * Behaviour verified:
 *   1. "View tools" is on every kind's row menu, with its data-agent-id.
 *   2. The panel lists each tool: name, description, classification pill,
 *      Used-by links to the skill editor ("—" when none); header count and
 *      last refresh time.
 *   3. Per-tool input-schema disclosure, closed by default.
 *   4. The raw-JSON disclosure fetches the manifest only when opened; Copy;
 *      its null and error states.
 *   5. Loading, error + Retry, never-fetched and zero-tools states.
 *   6. Refresh Manifest from the panel refreshes, then reloads the list;
 *      the removed-tools warning still shows above it.
 *   7. The Manifest column leads a fetched native row with its tool count.
 */

import type { McpServerResponse, ToolOut } from "@collhive/types";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { McpServersPageInner } from "./McpServersPageInner";

// The features call (`GET /api/admin/system/features`) is answered here, apart
// from the queued responses each test sets on fetchStub, so it never takes one.
const features = vi.hoisted(() => ({ local_mcp_servers: true }));
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
    String(input).includes("/api/admin/system/features")
      ? Promise.resolve(
          new Response(JSON.stringify(features), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          })
        )
      : stub(input, init)
  );
  return stub;
});

const router = vi.hoisted(() => ({ push: vi.fn() }));
const searchParams = vi.hoisted(() => ({ get: vi.fn(() => null as string | null) }));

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

function errorResponse(status: number, detail: string): Response {
  return jsonResponse({ detail }, status);
}

function makeServer(overrides: Partial<McpServerResponse> = {}): McpServerResponse {
  return {
    id: "n-1",
    name: "alpha",
    display_name: "Alpha",
    base_url: "https://mcp.example.com",
    kind: "native_mcp",
    auth_type: null,
    enabled: true,
    manifest_refreshed_at: null,
    tool_count: null,
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-25T10:00:00Z",
    ...overrides,
  } as McpServerResponse;
}

const TODAY = new Date();
TODAY.setHours(9, 14, 0, 0);
const TODAY_ISO = TODAY.toISOString();
const TODAY_TIME = TODAY.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

const TOOLS: ToolOut[] = [
  {
    name: "search_tickets",
    description: "Search the ticket queue",
    input_schema: { type: "object", properties: { query: { type: "string" } } },
    mutating: false,
    used_by: [
      { skill_id: "s-1", display_name: "Escalations" },
      { skill_id: "s-2", display_name: "Ticket Triage" },
    ],
    attached_by: [{ persona_id: "p-1", name: "Finance" }],
  },
  {
    name: "create_ticket",
    description: "Open a ticket",
    input_schema: null,
    mutating: true,
    used_by: [],
  },
  {
    name: "ping",
    description: null,
    input_schema: null,
    mutating: null,
    used_by: [],
    attached_by: [{ persona_id: "p-2", name: "Support" }],
  },
];

const MANIFEST = { tools: [{ name: "search_tickets", inputSchema: { type: "object" } }] };

type Handler = () => Response | Promise<Response>;

interface Routes {
  servers: McpServerResponse[];
  tools?: Handler;
  manifest?: Handler;
  refresh?: Handler;
  /** GET /api/admin/tools/mcp-servers — defaults to `servers`. */
  list?: Handler;
}

let routes: Routes;
const calls = { tools: 0, manifest: 0, refresh: 0 };

function stubFetch(r: Routes) {
  routes = r;
  fetchStub.mockImplementation(async (url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (/\/api\/admin\/tools\/mcp-servers\/[^/?]+\/tools$/.test(url) && method === "GET") {
      calls.tools++;
      return routes.tools ? routes.tools() : jsonResponse(TOOLS);
    }
    if (/\/api\/admin\/tools\/mcp-servers\/[^/?]+\/manifest$/.test(url) && method === "GET") {
      calls.manifest++;
      return routes.manifest
        ? routes.manifest()
        : jsonResponse({ manifest: MANIFEST, manifest_refreshed_at: TODAY_ISO });
    }
    if (/\/api\/admin\/tools\/mcp-servers\/[^/?]+\/refresh$/.test(url) && method === "POST") {
      calls.refresh++;
      return routes.refresh ? routes.refresh() : jsonResponse({});
    }
    if (/\/tools\/[^/?]+\/ask$/.test(url) && method === "PUT") {
      return jsonResponse({ mcp_server_id: "x", tool: "x", previous: "default", mode: "ask" });
    }
    if (/\/api\/admin\/tools\/api-wrappers($|\?)/.test(url)) return jsonResponse([]);
    if (/\/api\/admin\/tools\/mcp-servers($|\?)/.test(url) && method === "GET" && routes.list) {
      return routes.list();
    }
    // /api/admin/tools/mcp-servers (list) and anything else (tenant config etc.)
    return jsonResponse(routes.servers);
  });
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

async function openViewTools(name = "Alpha") {
  const user = userEvent.setup();
  renderPage();
  await screen.findByText(name);
  await user.click(screen.getByRole("button", { name: `Actions for ${name}` }));
  await user.click(screen.getByRole("menuitem", { name: "View tools" }));
  return user;
}

function panel() {
  return within(screen.getByRole("region", { name: /^Tools — / }));
}

beforeEach(() => {
  cleanup();
  features.local_mcp_servers = true;
  fetchStub.mockReset();
  router.push.mockReset();
  searchParams.get.mockReset();
  searchParams.get.mockReturnValue(null);
  localStorage.clear();
  calls.tools = 0;
  calls.manifest = 0;
  calls.refresh = 0;
});

describe("View tools — row menu", () => {
  it.each([
    // Names unlike the kind filter's labels, which show alongside the rows.
    ["native_mcp", "Ticket desk"],
    ["local", "Laptop files"],
    ["wrapper", "Billing API"],
  ])("a %s row offers View tools", async (kind, name) => {
    const user = userEvent.setup();
    stubFetch({
      servers: [
        makeServer({
          id: "x-1",
          display_name: name,
          kind,
          base_url: null,
          tool_count: kind === "native_mcp" ? 3 : null,
          manifest_refreshed_at: TODAY_ISO,
        }),
      ],
    });
    renderPage();
    await screen.findByText(name);

    await user.click(screen.getByRole("button", { name: `Actions for ${name}` }));
    const item = screen.getByRole("menuitem", { name: "View tools" });
    expect(item).toHaveAttribute("data-agent-id", "btn-view-tools-x-1");

    await user.click(item);
    expect(await screen.findByRole("region", { name: `Tools — ${name}` })).toBeInTheDocument();
    expect(await panel().findByText("search_tickets")).toBeInTheDocument();
    // Only a native row refreshes a fetched manifest.
    expect(panel().queryByRole("button", { name: "Refresh Manifest" }) !== null).toBe(
      kind === "native_mcp"
    );
  });
});

describe("View tools — Ask before running", () => {
  it("each tool shows its own Ask before running and saves a change", async () => {
    stubFetch({ servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })] });
    const tools = [
      { ...TOOLS[0], ask_mode: "default", asks: false },
      { ...TOOLS[1], ask_mode: "ask", asks: true },
      { ...TOOLS[2], ask_mode: "dont_ask", asks: false },
    ];
    routes.tools = () => jsonResponse(tools);
    await openViewTools();
    const p = panel();
    expect(await p.findByText("Default: doesn't ask")).toBeInTheDocument();
    expect(p.getByText("Always asks")).toBeInTheDocument();
    expect(p.getByText("Never asks")).toBeInTheDocument();
    const selects = p.getAllByLabelText("Ask before running") as HTMLSelectElement[];
    expect(selects.map((el) => el.value)).toEqual(["default", "ask", "dont_ask"]);

    await userEvent.setup().selectOptions(selects[0], "ask");
    await waitFor(() =>
      expect(
        fetchStub.mock.calls.some(
          ([u, init]) =>
            String(u).endsWith("/tools/search_tickets/ask") &&
            (init as RequestInit).method === "PUT" &&
            (init as RequestInit).body === JSON.stringify({ mode: "ask" })
        )
      ).toBe(true)
    );
  });
});

describe("View tools — the list", () => {
  it("lists each tool with its pill and Used-by links; header shows count and refresh time", async () => {
    stubFetch({
      servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })],
    });
    await openViewTools();

    const p = panel();
    expect(await p.findByText("3 tools")).toBeInTheDocument();
    expect(p.getByText(`Last refreshed Today ${TODAY_TIME}`)).toBeInTheDocument();

    const rows = within(p.getByRole("list", { name: "Tools on Alpha" })).getAllByRole("listitem");
    expect(rows).toHaveLength(3);

    const search = within(rows[0]);
    expect(search.getByText("search_tickets")).toHaveClass("font-mono");
    expect(search.getByText("Search the ticket queue")).toBeInTheDocument();
    expect(search.getByText("Read-only")).toBeInTheDocument();
    expect(search.getByRole("link", { name: "Escalations" })).toHaveAttribute(
      "href",
      "/admin/automations/skills?skill=s-1"
    );
    expect(search.getByRole("link", { name: "Ticket Triage" })).toHaveAttribute(
      "href",
      "/admin/automations/skills?skill=s-2"
    );

    const create = within(rows[1]);
    expect(create.getByText("Mutating")).toBeInTheDocument();
    expect(create.queryByRole("link")).not.toBeInTheDocument();
    expect(create.getByText("—")).toBeInTheDocument();

    expect(within(rows[2]).getByText("Unclassified")).toBeInTheDocument();
  });

  it("Used by names the personas attaching a tool, apart from the skills", async () => {
    stubFetch({
      servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO, persona_count: 2 })],
    });
    // The server row says how many shared personas attach it.
    renderPage();
    expect(await screen.findByText("Attached to 2 personas")).toBeInTheDocument();
    cleanup();
    await openViewTools();

    const rows = within(panel().getByRole("list", { name: "Tools on Alpha" })).getAllByRole(
      "listitem"
    );
    // Both kinds: the skills, then the personas under their own label.
    const search = within(rows[0]);
    expect(search.getByText("skills")).toBeInTheDocument();
    const personas = within(search.getByTestId("tool-attached-by-search_tickets"));
    expect(personas.getByText("· personas")).toBeInTheDocument();
    expect(personas.getByRole("link", { name: "Finance" })).toHaveAttribute(
      "href",
      "/admin/personas?persona=p-1"
    );
    expect(personas.queryByRole("link", { name: "Escalations" })).not.toBeInTheDocument();
    // Personas only: no "skills" label, no dash.
    const ping = within(rows[2]);
    expect(ping.getByRole("link", { name: "Support" })).toHaveAttribute(
      "href",
      "/admin/personas?persona=p-2"
    );
    expect(ping.queryByText("skills")).not.toBeInTheDocument();
    expect(ping.queryByText("—")).not.toBeInTheDocument();
    // Neither: the dash.
    expect(within(rows[1]).getByText("—")).toBeInTheDocument();
  });

  it("the input-schema disclosure is closed by default and shows formatted JSON", async () => {
    stubFetch({ servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })] });
    const user = await openViewTools();

    const rows = within(await panel().findByRole("list")).getAllByRole("listitem");
    const toggle = within(rows[0]).getByRole("button", { name: "Input schema" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(within(rows[0]).queryByText(/"query"/)).not.toBeInTheDocument();

    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const pre = rows[0].querySelector("pre");
    expect(pre?.textContent).toBe(JSON.stringify(TOOLS[0].input_schema, null, 2));

    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(rows[0].querySelector("pre")).toBeNull();

    const noSchema = within(rows[1]).getByRole("button", { name: "Input schema" });
    await user.click(noSchema);
    expect(within(rows[1]).getByText("No input schema")).toBeInTheDocument();
  });
});

describe("View tools — raw JSON", () => {
  it("fetches the manifest only when opened, pretty-prints it, and copies it", async () => {
    stubFetch({ servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })] });
    const user = await openViewTools();
    await panel().findByText("search_tickets");

    const toggle = panel().getByRole("button", { name: "View raw JSON" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(calls.manifest).toBe(0);

    await user.click(toggle);
    const pretty = JSON.stringify(MANIFEST, null, 2);
    const pre = await waitFor(() => {
      const el = document.querySelector('[data-agent-id="raw-manifest-n-1"]');
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    expect(pre.textContent).toBe(pretty);
    expect(calls.manifest).toBe(1);

    const writeText = vi.spyOn(navigator.clipboard, "writeText");
    await user.click(panel().getByRole("button", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith(pretty);
    expect(await panel().findByRole("button", { name: "Copied" })).toBeInTheDocument();
  });

  it("says No manifest stored when the manifest is null", async () => {
    stubFetch({
      servers: [makeServer({ id: "w-1", kind: "wrapper", display_name: "Alpha" })],
      manifest: () => jsonResponse({ manifest: null, manifest_refreshed_at: null }),
    });
    const user = await openViewTools();
    await panel().findByText("search_tickets");

    await user.click(panel().getByRole("button", { name: "View raw JSON" }));
    expect(await panel().findByText("No manifest stored")).toBeInTheDocument();
    expect(panel().queryByRole("button", { name: "Copy" })).not.toBeInTheDocument();
  });

  it("shows its own error, and Retry fetches again", async () => {
    let fail = true;
    stubFetch({
      servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })],
      manifest: () =>
        fail
          ? errorResponse(500, "manifest exploded")
          : jsonResponse({ manifest: MANIFEST, manifest_refreshed_at: TODAY_ISO }),
    });
    const user = await openViewTools();
    await panel().findByText("search_tickets");

    await user.click(panel().getByRole("button", { name: "View raw JSON" }));
    expect(await panel().findByRole("alert")).toHaveTextContent("manifest exploded");
    // The tool list itself is unaffected.
    expect(panel().getByText("search_tickets")).toBeInTheDocument();

    fail = false;
    await user.click(panel().getByRole("button", { name: "Retry" }));
    expect(await panel().findByRole("button", { name: "Copy" })).toBeInTheDocument();
    expect(calls.manifest).toBe(2);
  });

  it("fetches again on every open, so a reopen shows what is stored now", async () => {
    let stored: unknown = MANIFEST;
    stubFetch({
      servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })],
      manifest: () => jsonResponse({ manifest: stored, manifest_refreshed_at: TODAY_ISO }),
    });
    const user = await openViewTools();
    await panel().findByText("search_tickets");
    const toggle = panel().getByRole("button", { name: "View raw JSON" });
    const raw = () => document.querySelector('[data-agent-id="raw-manifest-n-1"]');

    await user.click(toggle);
    await waitFor(() => expect(raw()?.textContent).toBe(JSON.stringify(MANIFEST, null, 2)));
    await user.click(toggle);
    expect(raw()).toBeNull();

    stored = { tools: [{ name: "brand_new_tool" }] };
    await user.click(toggle);
    await waitFor(() => expect(raw()?.textContent).toContain("brand_new_tool"));
    expect(calls.manifest).toBe(2);
  });

  it("shows a malformed stored manifest as it is", async () => {
    stubFetch({
      servers: [makeServer({ tool_count: 0, manifest_refreshed_at: TODAY_ISO })],
      tools: () => jsonResponse([]),
      manifest: () => jsonResponse({ manifest: ["not", "a", "dict"], manifest_refreshed_at: null }),
    });
    const user = await openViewTools();
    await panel().findByText("This server publishes no tools.");

    await user.click(panel().getByRole("button", { name: "View raw JSON" }));
    await waitFor(() =>
      expect(document.querySelector('[data-agent-id="raw-manifest-n-1"]')?.textContent).toBe(
        JSON.stringify(["not", "a", "dict"], null, 2)
      )
    );
  });

  it("aria-controls names the region only while it exists", async () => {
    stubFetch({ servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })] });
    const user = await openViewTools();
    const rows = within(await panel().findByRole("list")).getAllByRole("listitem");
    const disclosures = [
      within(rows[0]).getByRole("button", { name: "Input schema" }),
      panel().getByRole("button", { name: "View raw JSON" }),
    ];
    for (const button of disclosures) {
      expect(button).not.toHaveAttribute("aria-controls");
      await user.click(button);
      await waitFor(() => {
        const id = button.getAttribute("aria-controls");
        expect(id && document.getElementById(id)).toBeTruthy();
      });
    }
  });
});

describe("View tools — states", () => {
  it("shows loading until the list arrives", async () => {
    let release: (r: Response) => void = () => {};
    stubFetch({
      servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })],
      tools: () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    });
    await openViewTools();

    expect(await panel().findByText("Loading tools…")).toBeInTheDocument();
    expect(panel().queryByRole("button", { name: "View raw JSON" })).not.toBeInTheDocument();

    release(jsonResponse(TOOLS));
    expect(await panel().findByText("search_tickets")).toBeInTheDocument();
    expect(panel().queryByText("Loading tools…")).not.toBeInTheDocument();
  });

  it("a load error offers Retry, which reloads the list", async () => {
    let fail = true;
    stubFetch({
      servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })],
      tools: () => (fail ? errorResponse(500, "tools exploded") : jsonResponse(TOOLS)),
    });
    const user = await openViewTools();

    expect(await panel().findByRole("alert")).toHaveTextContent("tools exploded");
    fail = false;
    await user.click(panel().getByRole("button", { name: "Retry" }));
    expect(await panel().findByText("search_tickets")).toBeInTheDocument();
    expect(calls.tools).toBe(2);
  });

  it("a native server never fetched says No manifest yet, with Refresh Manifest", async () => {
    stubFetch({ servers: [makeServer()], tools: () => jsonResponse([]) });
    await openViewTools();

    expect(await panel().findByText("No manifest yet.")).toBeInTheDocument();
    expect(panel().getByRole("button", { name: "Refresh Manifest" })).toBeInTheDocument();
    expect(panel().queryByText("0 tools")).not.toBeInTheDocument();
    expect(panel().queryByText(/publishes no tools/)).not.toBeInTheDocument();
  });

  it("zero tools says so", async () => {
    stubFetch({
      servers: [makeServer({ id: "w-1", kind: "wrapper", manifest_refreshed_at: TODAY_ISO })],
      tools: () => jsonResponse([]),
    });
    await openViewTools();

    expect(await panel().findByText("This server publishes no tools.")).toBeInTheDocument();
    expect(panel().getByText("0 tools")).toBeInTheDocument();
  });
});

describe("View tools — refresh from the panel", () => {
  it("refreshes the manifest, then reloads the list; the row and the removed-tools warning update too", async () => {
    let refreshed = false;
    stubFetch({
      servers: [makeServer()],
      tools: () => jsonResponse(refreshed ? TOOLS : []),
      refresh: () => {
        refreshed = true;
        routes.servers = [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })];
        return jsonResponse({
          tool_count: 3,
          manifest_refreshed_at: TODAY_ISO,
          reclassified_count: 0,
          removed_tools_in_use: [
            {
              mcp_tool: "old_tool",
              skills: [{ skill_id: "s-9", display_name: "Legacy" }],
              profiles: [],
            },
          ],
        });
      },
    });
    const user = await openViewTools();
    await panel().findByText("No manifest yet.");
    expect(calls.tools).toBe(1);

    await user.click(panel().getByRole("button", { name: "Refresh Manifest" }));

    expect(await panel().findByText("search_tickets")).toBeInTheDocument();
    expect(calls.refresh).toBe(1);
    // One tools request on open, ONE for the refresh (the row-change effect;
    // no second, explicit reload).
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(calls.tools).toBe(2);
    expect(panel().getByText("3 tools")).toBeInTheDocument();
    expect(panel().getByText(`Last refreshed Today ${TODAY_TIME}`)).toBeInTheDocument();
    expect(screen.getByText("Refreshed just now")).toBeInTheDocument();
    const warning = document.querySelector('[data-agent-id="removed-tools-warning-n-1"]');
    expect(warning).toHaveTextContent("old_tool: used by skill Legacy");
  });

  it("a failed refresh says so and keeps the panel", async () => {
    stubFetch({
      servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })],
      refresh: () => errorResponse(502, "upstream unreachable"),
    });
    const user = await openViewTools();
    await panel().findByText("search_tickets");

    await user.click(panel().getByRole("button", { name: "Refresh Manifest" }));

    expect(await panel().findByRole("alert")).toHaveTextContent("upstream unreachable");
    expect(panel().getByText("search_tickets")).toBeInTheDocument();
    // Reloaded anyway: a failed refresh may still have changed what is stored.
    await waitFor(() => expect(calls.tools).toBe(2));
  });

  it("a refresh that succeeded is not reported as failed when the page's own reload fails, and the list still reloads", async () => {
    let refreshed = false;
    stubFetch({
      servers: [makeServer()],
      tools: () => jsonResponse(refreshed ? TOOLS : []),
      refresh: () => {
        refreshed = true;
        return jsonResponse({
          tool_count: 3,
          manifest_refreshed_at: TODAY_ISO,
          reclassified_count: 0,
          removed_tools_in_use: [],
        });
      },
    });
    const user = await openViewTools();
    await panel().findByText("No manifest yet.");

    // From now on the page's server list fails to load.
    routes.list = () => errorResponse(500, "list exploded");
    await user.click(panel().getByRole("button", { name: "Refresh Manifest" }));

    expect(await panel().findByText("search_tickets")).toBeInTheDocument();
    expect(calls.refresh).toBe(1);
    expect(panel().queryByRole("alert")).not.toBeInTheDocument();
    expect(panel().getByText("3 tools")).toBeInTheDocument();
    // The stale row still says never fetched; the loaded list wins.
    expect(panel().queryByText("No manifest yet.")).not.toBeInTheDocument();
  });
});

describe("View tools — the panel follows the row", () => {
  const LATER_ISO = new Date(TODAY.getTime() + 60_000).toISOString();

  function refreshChangingTheManifest(onStored: () => void) {
    return () => {
      onStored();
      routes.servers = [makeServer({ tool_count: 3, manifest_refreshed_at: LATER_ISO })];
      return jsonResponse({
        tool_count: 3,
        manifest_refreshed_at: LATER_ISO,
        reclassified_count: 0,
        removed_tools_in_use: [],
      });
    };
  }

  it("an open raw-JSON block shows the new manifest after a refresh from the panel", async () => {
    let stored: unknown = { tools: [{ name: "BEFORE" }] };
    stubFetch({
      servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })],
      manifest: () => jsonResponse({ manifest: stored, manifest_refreshed_at: TODAY_ISO }),
      refresh: refreshChangingTheManifest(() => {
        stored = { tools: [{ name: "AFTER" }] };
      }),
    });
    const user = await openViewTools();
    await panel().findByText("search_tickets");
    const raw = () => document.querySelector('[data-agent-id="raw-manifest-n-1"]');

    await user.click(panel().getByRole("button", { name: "View raw JSON" }));
    await waitFor(() => expect(raw()?.textContent).toContain("BEFORE"));

    await user.click(panel().getByRole("button", { name: "Refresh Manifest" }));

    await waitFor(() => expect(raw()?.textContent).toContain("AFTER"));
    expect(raw()?.textContent).not.toContain("BEFORE");
    expect(calls.manifest).toBe(2);
  });

  it("a closed raw-JSON block fetches nothing on refresh", async () => {
    stubFetch({
      servers: [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })],
      refresh: refreshChangingTheManifest(() => {}),
    });
    const user = await openViewTools();
    await panel().findByText("search_tickets");

    await user.click(panel().getByRole("button", { name: "Refresh Manifest" }));
    await waitFor(() => expect(calls.tools).toBe(2));
    expect(screen.getByText("Refreshed just now")).toBeInTheDocument();
    expect(calls.manifest).toBe(0);
  });

  it("a Refresh Manifest from the ROW MENU while the panel is open reloads its list", async () => {
    let refreshed = false;
    stubFetch({
      servers: [makeServer()],
      tools: () => jsonResponse(refreshed ? TOOLS : []),
      refresh: () => {
        refreshed = true;
        routes.servers = [makeServer({ tool_count: 3, manifest_refreshed_at: TODAY_ISO })];
        return jsonResponse({
          tool_count: 3,
          manifest_refreshed_at: TODAY_ISO,
          reclassified_count: 0,
          removed_tools_in_use: [],
        });
      },
    });
    const user = await openViewTools();
    await panel().findByText("No manifest yet.");

    await user.click(screen.getByRole("button", { name: "Actions for Alpha" }));
    await user.click(screen.getByRole("menuitem", { name: "Refresh Manifest" }));

    expect(await panel().findByText("search_tickets")).toBeInTheDocument();
    expect(panel().getByText("3 tools")).toBeInTheDocument();
    expect(panel().queryByText(/publishes no tools/)).not.toBeInTheDocument();
    expect(panel().getByText(`Last refreshed Today ${TODAY_TIME}`)).toBeInTheDocument();
  });

  it("a stale row that says never fetched never hides the tools the panel loaded", async () => {
    // The background refresher fetched after the page loaded its list.
    stubFetch({ servers: [makeServer()], tools: () => jsonResponse(TOOLS) });
    await openViewTools();

    expect(await panel().findByText("search_tickets")).toBeInTheDocument();
    expect(panel().getByText("3 tools")).toBeInTheDocument();
    expect(panel().queryByText("No manifest yet.")).not.toBeInTheDocument();
  });
});

describe("Manifest column — tool count", () => {
  it("leads a fetched native row with its count; others are unchanged", async () => {
    stubFetch({
      servers: [
        makeServer({
          id: "n-1",
          display_name: "Many",
          tool_count: 12,
          manifest_refreshed_at: TODAY_ISO,
        }),
        makeServer({
          id: "n-2",
          display_name: "Single",
          tool_count: 1,
          manifest_refreshed_at: TODAY_ISO,
        }),
        makeServer({ id: "n-3", display_name: "Unfetched" }),
        makeServer({
          id: "w-1",
          display_name: "Wrapped",
          kind: "wrapper",
          manifest_refreshed_at: TODAY_ISO,
        }),
        makeServer({ id: "l-1", display_name: "Locally", kind: "local", base_url: null }),
      ],
    });
    renderPage();
    await screen.findByText("Many");

    const table = screen.getByRole("table", { name: "MCP servers" });
    const manifestCell = (name: string) => {
      const row = within(table).getByText(name).closest("tr") as HTMLElement;
      const cells = within(row).getAllByRole("cell");
      return cells[4].textContent;
    };
    expect(manifestCell("Many")).toBe(`12 tools · Today ${TODAY_TIME}`);
    expect(manifestCell("Single")).toBe(`1 tool · Today ${TODAY_TIME}`);
    expect(manifestCell("Unfetched")).toBe("Never");
    expect(manifestCell("Wrapped")).toBe(`Today ${TODAY_TIME}`);
    expect(manifestCell("Locally")).toBe("—");
  });
});

describe("the Local filter while local servers are parked", () => {
  it("is hidden when no local server exists", async () => {
    features.local_mcp_servers = false;
    stubFetch({
      servers: [makeServer({ id: "n-1", display_name: "Ticket desk", kind: "native_mcp" })],
    });
    renderPage();
    await screen.findByText("Ticket desk");
    expect(screen.getByRole("radio", { name: "Native MCP" })).toBeInTheDocument();
    expect(screen.queryByRole("radio", { name: "Local" })).not.toBeInTheDocument();
  });

  it("shows while a local server exists, so it stays easy to find", async () => {
    features.local_mcp_servers = false;
    stubFetch({
      servers: [
        makeServer({ id: "l-1", display_name: "Laptop files", kind: "local", base_url: null }),
      ],
    });
    renderPage();
    await screen.findByText("Laptop files");
    expect(screen.getByRole("radio", { name: "Local" })).toBeInTheDocument();
  });
});
