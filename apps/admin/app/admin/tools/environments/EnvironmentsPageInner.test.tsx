/**
 * Sociable tests for the admin Environments list.
 *
 * Cluster: EnvironmentsPageInner → DataTable / RowMenu /
 * DeleteEnvironmentModal → useClient (real) → fetch (seam). External
 * seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Each environment's name, slug, base image, package and tool counts
 *      and enabled state; the name links to its edit page.
 *   2. The empty state offers "New environment".
 *   3. The Status column carries each environment's image and test
 *      badges, in text, with a stale badge's reason as its tooltip.
 *   4. The row menu is Edit, View tools, Disable (Enable when off), then Delete; View tools opens the
 *      shared tools panel with that environment's tools.
 *   5. Delete from the row menu: a ConfirmModal; a 409 keeps it open with
 *      the blockers inline; a success removes the row.
 *   6. A same-route agent navigate reloads the list.
 */
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { EnvironmentsPageInner } from "./EnvironmentsPageInner";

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
  usePathname: () => "/admin/tools/environments",
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function env(over: Record<string, unknown>) {
  return {
    id: "env-1",
    name: "py",
    display_name: "Python sandbox",
    enabled: true,
    base_image: "python:3.12-slim",
    packages: ["git"],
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
    ...over,
  };
}

const TOOL = {
  name: "t",
  description: "",
  input_schema: { type: "object", properties: {} },
  argv_template: ["true"],
  timeout_seconds: 60,
  read_only: false,
  destructive: false,
  position: 0,
};

function toolsFor(id: string) {
  return [
    {
      name: `${id}_run`,
      description: `Runs in ${id}`,
      input_schema: { type: "object", properties: {} },
      mutating: false,
      used_by: [],
    },
  ];
}

function routeFetch(list: () => unknown[], onDelete?: (id: string) => Response) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/api/admin/tools/environments") && method === "GET") {
      return Promise.resolve(jsonResponse(list()));
    }
    const tools = /\/api\/admin\/tools\/mcp-servers\/([^/]+)\/tools$/.exec(url);
    if (tools && method === "GET") return Promise.resolve(jsonResponse(toolsFor(tools[1])));
    const del = /\/api\/admin\/tools\/environments\/([^/]+)$/.exec(url);
    if (del && method === "DELETE" && onDelete) return Promise.resolve(onDelete(del[1]));
    return Promise.resolve(jsonResponse({}));
  });
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <EnvironmentsPageInner />
    </AuthProvider>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  searchParams.value = new URLSearchParams();
  localStorage.clear();
});

describe("EnvironmentsPageInner", () => {
  it("lists name, slug, base image, package and tool counts and enabled state", async () => {
    routeFetch(() => [
      env({}),
      env({
        id: "env-2",
        name: "blender",
        display_name: "Blender",
        enabled: false,
        base_image: "debian:trixie-slim",
        packages: [],
        tools: [TOOL, { ...TOOL, name: "u", position: 1 }],
      }),
    ]);
    renderPage();

    const link = await screen.findByRole("link", { name: "Python sandbox" });
    expect(screen.queryByTestId("environments-inert-note")).not.toBeInTheDocument();
    expect(screen.queryByText(/Not active yet/)).not.toBeInTheDocument();
    expect(link).toHaveAttribute("href", "/admin/tools/environments/env-1");
    const table = screen.getByRole("table", { name: "Environments" });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("py");
    expect(rows[0]).toHaveTextContent("python:3.12-slim");
    expect(rows[0]).toHaveTextContent("1 package");
    expect(rows[0]).toHaveTextContent("0 tools");
    expect(rows[0]).toHaveTextContent("Enabled");
    expect(rows[1]).toHaveTextContent("0 packages");
    expect(rows[1]).toHaveTextContent("2 tools");
    expect(rows[1]).toHaveTextContent("Disabled");

    await userEvent.setup().click(screen.getByRole("button", { name: "New environment" }));
    expect(routerPush).toHaveBeenCalledWith("/admin/tools/environments/new");
  });

  it("reloads when the assistant navigates to this very route", async () => {
    let rows = [env({})];
    routeFetch(() => rows);
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });

    rows = [env({}), env({ id: "env-9", display_name: "Fresh sandbox" })];
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/tools/environments" } })
      );
    });

    expect(await screen.findByRole("link", { name: "Fresh sandbox" })).toBeInTheDocument();
  });

  it("shows a muted '<N> running' only for an environment with live sandboxes", async () => {
    routeFetch(() => [
      env({ running_sessions: 2 }),
      env({ id: "env-2", name: "blender", display_name: "Blender", running_sessions: 0 }),
    ]);
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    const counts = screen.getAllByTestId("environment-running-count");
    expect(counts).toHaveLength(1);
    expect(counts[0]).toHaveTextContent("2 running");
    const rows = within(screen.getByRole("table", { name: "Environments" }))
      .getAllByRole("row")
      .slice(1);
    expect(rows[0]).toContainElement(counts[0]);
    expect(rows[1]).not.toHaveTextContent("running");
    // The note opens the Running sandboxes page.
    expect(counts[0]).toHaveAttribute("href", "/admin/tools/environments/sandboxes");
  });

  it("opens Running sandboxes from the header button", async () => {
    routeFetch(() => [env()]);
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    await userEvent.click(screen.getByRole("button", { name: "Running sandboxes" }));
    expect(routerPush).toHaveBeenCalledWith("/admin/tools/environments/sandboxes");
  });

  it("shows each environment's image and test badges in the Status column", async () => {
    routeFetch(() => [
      env({}),
      env({
        id: "env-2",
        name: "blender",
        display_name: "Blender",
        image_status: "stale",
        test_status: "stale",
      }),
      env({
        id: "env-3",
        name: "fresh",
        display_name: "Fresh",
        image_status: "building",
        test_status: "untested",
      }),
    ]);
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });

    const rows = within(screen.getByRole("table", { name: "Environments" }))
      .getAllByRole("row")
      .slice(1);
    expect(within(rows[0]).getByTestId("environment-image-badge")).toHaveTextContent("Image ready");
    expect(within(rows[0]).getByTestId("environment-test-badge")).toHaveTextContent("Tests passed");

    const staleImage = within(rows[1]).getByTestId("environment-image-badge");
    expect(staleImage).toHaveTextContent("Image out of date");
    expect(staleImage).toHaveAttribute(
      "title",
      "The base image or packages changed since the last successful build."
    );
    const staleTest = within(rows[1]).getByTestId("environment-test-badge");
    expect(staleTest).toHaveTextContent("Test out of date");
    expect(staleTest).toHaveAttribute("title", "The definition changed since the last test.");
    // The list keeps the reason in the tooltip, not a line under the badge.
    expect(within(rows[1]).queryByText("The definition changed since the last test.")).toBeNull();

    expect(within(rows[2]).getByTestId("environment-image-badge")).toHaveTextContent(
      "Image building"
    );
    expect(within(rows[2]).getByTestId("environment-test-badge")).toHaveTextContent("Untested");
  });

  it("offers 'New environment' from the empty state", async () => {
    const user = userEvent.setup();
    routeFetch(() => []);
    renderPage();
    expect(await screen.findByText(/No environments yet/)).toBeInTheDocument();
    const buttons = screen.getAllByRole("button", { name: "New environment" });
    // The header's and the empty state's own.
    expect(buttons).toHaveLength(2);
    await user.click(buttons[1]);
    expect(routerPush).toHaveBeenCalledWith("/admin/tools/environments/new");
  });

  it("deletes from the row menu: a 409 shows its blockers inline, then a success removes the row", async () => {
    const user = userEvent.setup();
    let rows = [env({})];
    let refuse = true;
    routeFetch(
      () => rows,
      () => {
        if (refuse) {
          return jsonResponse(
            { detail: "2 skill(s) use this environment ('A', 'B'); reassign or delete them first" },
            409
          );
        }
        rows = [];
        return jsonResponse(null, 204);
      }
    );
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });

    await user.click(screen.getByRole("button", { name: "Actions for Python sandbox" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    expect(await within(dialog).findByTestId("delete-environment-blockers")).toHaveTextContent(
      "2 skill(s) use this environment ('A', 'B'); reassign or delete them first"
    );
    expect(screen.getByRole("link", { name: "Python sandbox" })).toBeInTheDocument();

    refuse = false;
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(screen.queryByRole("link", { name: "Python sandbox" })).toBeNull());
  });

  it("the row menu is Edit, View tools, Disable, Delete — and View tools opens that environment's tools", async () => {
    const user = userEvent.setup();
    routeFetch(() => [env({}), env({ id: "env-2", display_name: "Blender" })]);
    renderPage();
    await screen.findByRole("link", { name: "Blender" });

    await user.click(screen.getByRole("button", { name: "Actions for Blender" }));
    expect(screen.getAllByRole("menuitem").map((m) => m.textContent)).toEqual([
      "Edit",
      "View tools",
      "Disable",
      "Delete",
    ]);
    await user.click(screen.getByRole("menuitem", { name: "View tools" }));

    expect(await screen.findByText("Tools — Blender")).toBeInTheDocument();
    expect(await screen.findByText("env-2_run")).toBeInTheDocument();
    expect(screen.queryByText("env-1_run")).not.toBeInTheDocument();
    expect(
      fetchStub.mock.calls.some(([u]) =>
        String(u).endsWith("/api/admin/tools/mcp-servers/env-2/tools")
      )
    ).toBe(true);
  });

  it("the environment's tools carry the Ask before running control", async () => {
    const user = userEvent.setup();
    routeFetch(() => [env({}), env({ id: "env-2", display_name: "Blender" })]);
    renderPage();
    await screen.findByRole("link", { name: "Blender" });
    await user.click(screen.getByRole("button", { name: "Actions for Blender" }));
    await user.click(screen.getByRole("menuitem", { name: "View tools" }));
    expect(await screen.findByText("env-2_run")).toBeInTheDocument();
    expect(await screen.findByLabelText("Ask before running")).toBeInTheDocument();
  });

  it("View tools opens under its own row and Escape returns focus to that row's menu trigger", async () => {
    const user = userEvent.setup();
    routeFetch(() => [env({}), env({ id: "env-2", display_name: "Blender" })]);
    renderPage();
    await screen.findByRole("link", { name: "Blender" });

    const trigger = screen.getByRole("button", { name: "Actions for Blender" });
    await user.click(trigger);
    await user.click(screen.getByRole("menuitem", { name: "View tools" }));
    const panel = await screen.findByText("Tools — Blender");
    expect(await screen.findByText("env-2_run")).toBeInTheDocument();
    // Under the Blender row, not after the table.
    const row = screen.getByRole("link", { name: "Blender" }).closest("tr") as HTMLElement;
    expect(row.nextElementSibling).toContainElement(panel);

    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByText("Tools — Blender")).not.toBeInTheDocument());
    expect(trigger).toHaveFocus();
  });

  it("deleting the environment whose tools are open closes the panel", async () => {
    const user = userEvent.setup();
    // The reload after the delete still lists the row (stale list), so only
    // onDeleted's own clear can take the panel away.
    const rows = [env({}), env({ id: "env-2", display_name: "Blender" })];
    routeFetch(
      () => rows,
      () => new Response(null, { status: 204 })
    );
    renderPage();
    await screen.findByRole("link", { name: "Blender" });
    await user.click(screen.getByRole("button", { name: "Actions for Blender" }));
    await user.click(screen.getByRole("menuitem", { name: "View tools" }));
    expect(await screen.findByText("Tools — Blender")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Actions for Blender" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    await user.click(
      await within(await screen.findByRole("dialog")).findByRole("button", { name: "Delete" })
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("link", { name: "Blender" })).toBeInTheDocument();
    expect(screen.queryByText("Tools — Blender")).not.toBeInTheDocument();
  });
});

describe("Import definition", () => {
  it("imports a workspace definition and opens the new environment", async () => {
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (method === "GET") return Promise.resolve(jsonResponse([env({})]));
      if (url.endsWith("/definitions/preview")) {
        return Promise.resolve(
          jsonResponse({
            kind: "workspace",
            id: "text-tools",
            name: "Text tools",
            description: "",
            version: "1.0.0",
            requires: { definition_schema: 1 },
            compatible: true,
            incompatible: null,
            files: [{ path: "definition.yaml", sha256: "c".repeat(64), size: 900 }],
            source: null,
            entry: null,
            needs: { tools: ["count_words"], tools_read_from_code: false },
          })
        );
      }
      if (url.endsWith("/definitions/import")) {
        return Promise.resolve(jsonResponse({ kind: "workspace", server_id: "env-new" }, 201));
      }
      return Promise.resolve(jsonResponse({}, 404));
    });
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Import definition" }));
    await user.upload(
      screen.getByLabelText("Definition file"),
      new File(["kind: workspace"], "definition.yaml", { type: "application/yaml" })
    );
    expect(await screen.findByText("count_words")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith("/admin/tools/environments/env-new")
    );
  });
});

describe("Start from a definition", () => {
  it("opens the catalogue of workspaces and uses an entry", async () => {
    const entry = {
      source_id: "src-1",
      source_name: "Acme mirror",
      kind: "workspace",
      id: "text-tools",
      name: "Text tools",
      summary: "Counts words.",
      latest_version: "1.0.0",
      versions: ["1.0.0"],
      unavailable_versions: [],
      imported_as: [],
    };
    fetchStub.mockImplementation((url: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/definitions/catalog/preview")) {
        return Promise.resolve(
          jsonResponse({
            kind: "workspace",
            id: "text-tools",
            name: "Text tools",
            description: "",
            version: "1.0.0",
            requires: { definition_schema: 1 },
            compatible: true,
            incompatible: null,
            files: [{ path: "definition.yaml", sha256: "c".repeat(64), size: 900 }],
            source: null,
            entry: null,
            needs: { tools: ["count_words"], tools_read_from_code: false },
          })
        );
      }
      if (url.includes("/definitions/catalog/use")) {
        return Promise.resolve(jsonResponse({ kind: "workspace", server_id: "env-new" }, 201));
      }
      if (url.includes("/definitions/catalog")) {
        return Promise.resolve(
          jsonResponse({
            entries: [entry],
            sources: [{ id: "src-1", display_name: "Acme mirror" }],
            unavailable_count: 0,
          })
        );
      }
      if (method === "GET") return Promise.resolve(jsonResponse([env({})]));
      return Promise.resolve(jsonResponse({}, 404));
    });
    renderPage();
    await screen.findByRole("link", { name: "Python sandbox" });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Start from a definition" }));
    await screen.findByTestId("catalog-entry-text-tools");
    expect(
      fetchStub.mock.calls.some(([u]) => String(u).endsWith("catalog?kind=workspace&refresh=false"))
    ).toBe(true);
    await user.click(screen.getByRole("button", { name: "Choose" }));
    await user.click(screen.getByRole("button", { name: "Preview definition" }));
    expect(await screen.findByText("count_words")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Use this definition" }));
    await waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith("/admin/tools/environments/env-new")
    );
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
                kind: "workspace",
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
});

describe("Runner filter", () => {
  const onRunner = (id: string, runnerName: string, runnerId: string) =>
    env({
      id,
      display_name: id,
      runner: { id: runnerId, display_name: runnerName, is_default: false, enabled: true },
    });

  it("lists only the environments on the runner named by ?runner=, and says so", async () => {
    searchParams.value = new URLSearchParams("runner=r2");
    routeFetch(() => [onRunner("on-berlin", "Berlin", "r1"), onRunner("on-paris", "Paris", "r2")]);
    renderPage();
    expect(await screen.findByRole("link", { name: "on-paris" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "on-berlin" })).toBeNull();
    const note = screen.getByTestId("runner-filter-note");
    expect(note).toHaveTextContent("Showing only the environments on Paris.");
    expect(within(note).getByRole("link", { name: "Show all" })).toHaveAttribute(
      "href",
      "/admin/tools/environments"
    );
  });

  it("lists everything without ?runner=", async () => {
    routeFetch(() => [onRunner("on-berlin", "Berlin", "r1"), onRunner("on-paris", "Paris", "r2")]);
    renderPage();
    expect(await screen.findByRole("link", { name: "on-paris" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "on-berlin" })).toBeInTheDocument();
    expect(screen.queryByTestId("runner-filter-note")).toBeNull();
  });
});
