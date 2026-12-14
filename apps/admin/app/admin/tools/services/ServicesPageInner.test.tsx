/**
 * Sociable tests for the admin Services page.
 *
 * Cluster: ServicesPageInner -> DataTable / ServiceStatusBadges / RowMenu /
 * McpServerToolsPanel / DeleteServiceModal (ConfirmModal) -> useClient (real)
 * -> fetch (seam). External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. A row per service: link to its page, runtime, the published version or
 *      "Not published", Enabled / Unpublished changes / image / extraction
 *      badges, and "N missing" secrets.
 *   2. The empty state and the New service action; the assistant's navigate
 *      reloads the list.
 *   3. The row menu: Edit, View tools (the shared panel) and Delete (a plain
 *      confirm that shows a 409's blockers inline and reloads on success).
 */
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { ServicesPageInner } from "./ServicesPageInner";
import { BASE, calls, jsonResponse, revision, routeFetch, service } from "./testSupport";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
const routerPush = vi.hoisted(() => vi.fn());
const searchParams = vi.hoisted(() => ({ value: new URLSearchParams() }));
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  useSearchParams: () => searchParams.value,
  usePathname: () => "/admin/tools/services",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <ServicesPageInner />
    </AuthProvider>
  );
}

const PUBLISHED = service({
  id: "svc-1",
  display_name: "Customer lookup",
  has_unpublished_changes: false,
  draft_revision: revision(),
  latest_revision: revision(),
});
const UNPUBLISHED = service({
  id: "svc-2",
  display_name: "Ticket search",
  runtime: "node",
  published_revision: null,
  published_at: null,
  has_unpublished_changes: true,
  missing_secrets: ["API_KEY", "REGION"],
  image_status: "building",
  latest_revision: revision({ id: "r9", number: 4, status: "running" }),
  draft_revision: null,
});
const CHANGED = service({
  id: "svc-3",
  display_name: "Old report",
  enabled: false,
  latest_revision: revision({
    id: "r5",
    number: 5,
    status: "failed",
    error: "SyntaxError (line 2): x",
  }),
});

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  searchParams.value = new URLSearchParams();
  localStorage.clear();
});

describe("ServicesPageInner", () => {
  it("lists each service with its runtime, version, state and missing secrets", async () => {
    routeFetch(fetchStub, { [`GET ${BASE}`]: () => [PUBLISHED, UNPUBLISHED, CHANGED] });
    renderPage();

    expect(await screen.findByRole("link", { name: "Customer lookup" })).toHaveAttribute(
      "href",
      "/admin/tools/services/svc-1"
    );
    const table = screen.getByRole("table", { name: "Services" });
    expect(
      within(table)
        .getAllByRole("columnheader")
        .map((h) => h.textContent)
    ).toEqual(expect.arrayContaining(["Service", "Runtime", "Version", "Status", "Secrets"]));
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(3);

    expect(rows[0]).toHaveTextContent("Python");
    expect(rows[0]).toHaveTextContent("v1");
    expect(rows[0]).toHaveTextContent("Enabled");
    expect(rows[0]).not.toHaveTextContent("Unpublished changes");
    expect(rows[0]).toHaveTextContent("Image ready");
    expect(rows[0]).not.toHaveTextContent("missing");

    expect(rows[1]).toHaveTextContent("Node.js");
    expect(rows[1]).toHaveTextContent("Not published");
    // Nothing is published, so "Unpublished changes" would be noise.
    expect(rows[1]).not.toHaveTextContent("Unpublished changes");
    expect(rows[1]).toHaveTextContent("Image building");
    expect(rows[1]).toHaveTextContent("Extracting tools");
    expect(rows[1]).toHaveTextContent("2 missing");

    expect(rows[2]).toHaveTextContent("Disabled");
    expect(rows[2]).toHaveTextContent("Unpublished changes");
    expect(within(rows[2]).getByTestId("service-extraction-badge")).toHaveAttribute(
      "title",
      "SyntaxError (line 2): x"
    );
  });

  it("shows the empty state with a New service action", async () => {
    routeFetch(fetchStub, { [`GET ${BASE}`]: () => [] });
    renderPage();
    expect(
      await screen.findByText(
        "No services yet. A service is a tool you write once and CollHive runs as each employee."
      )
    ).toBeInTheDocument();
    const user = userEvent.setup();
    const buttons = screen.getAllByRole("button", { name: /New service/ });
    await user.click(buttons[buttons.length - 1]);
    expect(routerPush).toHaveBeenCalledWith("/admin/tools/services/new");
  });

  it("shows a load error", async () => {
    routeFetch(fetchStub, { [`GET ${BASE}`]: () => jsonResponse({ detail: "Boom" }, 500) });
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("Boom");
  });

  it("reloads when the assistant navigates to this page", async () => {
    let list = [PUBLISHED];
    routeFetch(fetchStub, { [`GET ${BASE}`]: () => list });
    renderPage();
    await screen.findByRole("link", { name: "Customer lookup" });
    list = [PUBLISHED, UNPUBLISHED];
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/tools/services" } })
      );
    });
    expect(await screen.findByRole("link", { name: "Ticket search" })).toBeInTheDocument();
  });

  it("opens the service from the row menu", async () => {
    routeFetch(fetchStub, { [`GET ${BASE}`]: () => [PUBLISHED] });
    renderPage();
    await screen.findByRole("link", { name: "Customer lookup" });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Actions for Customer lookup" }));
    await user.click(await screen.findByRole("menuitem", { name: "Edit" }));
    expect(routerPush).toHaveBeenCalledWith("/admin/tools/services/svc-1");
  });

  it("views the tools employees get in the shared panel (the service is an MCP server)", async () => {
    routeFetch(fetchStub, {
      [`GET ${BASE}`]: () => [PUBLISHED],
      "GET /api/admin/tools/mcp-servers/svc-1/tools": () => [
        { name: "greet", description: "Say hello", input_schema: { type: "object" } },
      ],
      "GET /api/admin/tools/mcp-servers/svc-1/manifest": () => ({
        manifest: null,
        refreshed_at: null,
      }),
    });
    renderPage();
    await screen.findByRole("link", { name: "Customer lookup" });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Actions for Customer lookup" }));
    await user.click(await screen.findByRole("menuitem", { name: "View tools" }));
    expect(await screen.findByText("greet")).toBeInTheDocument();
    expect(calls(fetchStub, "GET", "/api/admin/tools/mcp-servers/svc-1/tools")).toHaveLength(1);
  });

  describe("Delete", () => {
    async function openDelete() {
      const user = userEvent.setup();
      await screen.findByRole("link", { name: "Customer lookup" });
      await user.click(screen.getByRole("button", { name: "Actions for Customer lookup" }));
      await user.click(await screen.findByRole("menuitem", { name: "Delete" }));
      return { user, dialog: await screen.findByRole("dialog") };
    }

    it("is a plain confirm; a 409 stays inline and the dialog open", async () => {
      routeFetch(fetchStub, {
        [`GET ${BASE}`]: () => [PUBLISHED],
        [`DELETE ${BASE}/svc-1`]: () =>
          jsonResponse({ detail: "Still used by the skill Weekly report" }, 409),
      });
      renderPage();
      const { user, dialog } = await openDelete();
      expect(within(dialog).queryByRole("textbox")).not.toBeInTheDocument();
      await user.click(within(dialog).getByRole("button", { name: "Delete" }));
      expect(await screen.findByTestId("delete-service-blockers")).toHaveTextContent(
        "Still used by the skill Weekly report"
      );
      expect(screen.getByRole("dialog")).toBeInTheDocument();
    });

    it("deletes and reloads the list", async () => {
      let list = [PUBLISHED];
      routeFetch(fetchStub, {
        [`GET ${BASE}`]: () => list,
        [`DELETE ${BASE}/svc-1`]: () => {
          list = [];
          return jsonResponse(null, 204);
        },
      });
      renderPage();
      const { user, dialog } = await openDelete();
      await user.click(within(dialog).getByRole("button", { name: "Delete" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
      expect(calls(fetchStub, "DELETE")).toHaveLength(1);
      expect(await screen.findByText(/No services yet/)).toBeInTheDocument();
    });
  });
});

describe("Import definition", () => {
  const PREVIEW = {
    kind: "service",
    id: "smb-share",
    name: "SMB shares",
    description: "",
    version: "1.0.0",
    requires: { definition_schema: 1, context_api: 1 },
    compatible: true,
    incompatible: null,
    files: [{ path: "definition.yaml", sha256: "a".repeat(64), size: 100 }],
    source: "x = 1\n",
    entry: "service.py",
    needs: { tools_read_from_code: true, network_allowlist: [], secrets: [] },
  };

  it("opens the import panel, previews a picked file and opens the new service", async () => {
    // A multipart body is not JSON, so this route table is its own.
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (method === "GET") return Promise.resolve(jsonResponse([PUBLISHED]));
      if (url.endsWith("/definitions/preview")) return Promise.resolve(jsonResponse(PREVIEW));
      if (url.endsWith("/definitions/import")) {
        return Promise.resolve(jsonResponse({ kind: "service", server_id: "svc-new" }, 201));
      }
      return Promise.resolve(jsonResponse({}, 404));
    });
    renderPage();
    await screen.findByRole("link", { name: "Customer lookup" });
    expect(screen.queryByTestId("import-definition-panel")).not.toBeInTheDocument();

    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Import definition" }));
    expect(screen.getByTestId("import-definition-panel")).toBeInTheDocument();
    await user.upload(
      screen.getByLabelText("Definition file"),
      new File(["zip"], "d.zip", { type: "application/zip" })
    );
    expect(await screen.findByTestId("definition-preview")).toBeInTheDocument();
    expect(screen.getByLabelText("Display name")).toHaveValue("SMB shares");
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(routerPush).toHaveBeenCalledWith("/admin/tools/services/svc-new"));
  });

  it("closes the panel from its Close button", async () => {
    routeFetch(fetchStub, { [`GET ${BASE}`]: () => [PUBLISHED] });
    renderPage();
    await screen.findByRole("link", { name: "Customer lookup" });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Import definition" }));
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByTestId("import-definition-panel")).not.toBeInTheDocument();
  });
});

describe("Start from a definition", () => {
  const CATALOG = `GET /api/admin/tools/definitions/catalog?kind=service&refresh=false`;

  it("opens the catalogue of services and closes the import panel when it opens", async () => {
    fetchStub.mockImplementation((url: string) => {
      if (url.includes("/definitions/catalog"))
        return Promise.resolve(jsonResponse({ entries: [], sources: [], unavailable_count: 0 }));
      return Promise.resolve(jsonResponse([PUBLISHED]));
    });
    renderPage();
    await screen.findByRole("link", { name: "Customer lookup" });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Import definition" }));
    await user.click(screen.getByRole("button", { name: "Start from a definition" }));
    expect(await screen.findByTestId("start-from-definition-panel")).toBeInTheDocument();
    expect(screen.queryByTestId("import-definition-panel")).not.toBeInTheDocument();
    expect(await screen.findByTestId("no-sources")).toBeInTheDocument();
    expect(CATALOG).toContain("kind=service");
    expect(
      fetchStub.mock.calls.some(([u]) => String(u).endsWith("catalog?kind=service&refresh=false"))
    ).toBe(true);
  });
});

describe("Start from a definition, opened from a source", () => {
  it("opens the panel on the definition named by ?start=", async () => {
    searchParams.value = new URLSearchParams("start=src-1:smb-share");
    fetchStub.mockImplementation((url: string) => {
      if (String(url).includes("/definitions/catalog"))
        return Promise.resolve(
          jsonResponse({
            entries: [
              {
                source_id: "src-1",
                source_name: "Acme",
                kind: "service",
                id: "smb-share",
                name: "SMB share",
                summary: "",
                latest_version: "1.0.0",
                versions: ["1.0.0"],
                unavailable_versions: [],
                imported_as: [],
              },
            ],
            sources: [{ id: "src-1", display_name: "Acme", fetched_at: null, fetch_error: null }],
            unavailable_count: 0,
          })
        );
      return Promise.resolve(jsonResponse([]));
    });
    renderPage();
    expect(await screen.findByTestId("start-from-definition-panel")).toBeInTheDocument();
    expect(await screen.findByTestId("catalog-use-src-1-smb-share")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Choose" })).not.toBeInTheDocument();
  });

  it("stays closed without the parameter", async () => {
    fetchStub.mockImplementation(() => Promise.resolve(jsonResponse([])));
    renderPage();
    await screen.findByRole("button", { name: "Start from a definition" });
    expect(screen.queryByTestId("start-from-definition-panel")).not.toBeInTheDocument();
  });

  const emptyCatalog = () => {
    fetchStub.mockImplementation((url: string) =>
      Promise.resolve(
        String(url).includes("/definitions/catalog")
          ? jsonResponse({ entries: [], sources: [], unavailable_count: 0 })
          : jsonResponse([])
      )
    );
  };

  it("says so when ?start= names a definition that is not on offer, with nothing selected", async () => {
    searchParams.value = new URLSearchParams("start=src-1:gone");
    emptyCatalog();
    renderPage();
    expect(await screen.findByTestId("start-from-definition-panel")).toBeInTheDocument();
    expect(
      await screen.findByText("That definition is not on offer here (its source may be disabled).")
    ).toBeInTheDocument();
    expect(screen.queryByTestId(/^catalog-use-/)).not.toBeInTheDocument();
  });

  it("ignores a malformed ?start= value", async () => {
    searchParams.value = new URLSearchParams("start=nonsense");
    emptyCatalog();
    renderPage();
    await screen.findByRole("button", { name: "Start from a definition" });
    expect(screen.queryByTestId("start-from-definition-panel")).not.toBeInTheDocument();
  });
});

describe("Runner filter", () => {
  const onRunner = (id: string, name: string, runnerId: string) =>
    service({
      id,
      display_name: name,
      runner: {
        id: runnerId,
        display_name: `Runner ${runnerId}`,
        is_default: false,
        enabled: true,
      },
    });

  it("lists only the services on the runner named by ?runner=, and says so", async () => {
    searchParams.value = new URLSearchParams("runner=r2");
    routeFetch(fetchStub, {
      [`GET ${BASE}`]: () => [onRunner("s1", "On one", "r1"), onRunner("s2", "On two", "r2")],
    });
    renderPage();
    expect(await screen.findByRole("link", { name: "On two" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "On one" })).toBeNull();
    const note = screen.getByTestId("runner-filter-note");
    expect(note).toHaveTextContent("Showing only the services on Runner r2.");
    expect(within(note).getByRole("link", { name: "Show all" })).toHaveAttribute(
      "href",
      "/admin/tools/services"
    );
  });

  it("lists everything without ?runner=", async () => {
    routeFetch(fetchStub, {
      [`GET ${BASE}`]: () => [onRunner("s1", "On one", "r1"), onRunner("s2", "On two", "r2")],
    });
    renderPage();
    expect(await screen.findByRole("link", { name: "On two" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "On one" })).toBeInTheDocument();
    expect(screen.queryByTestId("runner-filter-note")).toBeNull();
  });
});
