/**
 * Sociable tests for the Definitions panel of a definition source.
 *
 * Cluster: DefinitionSourcesTab -> SourceDefinitionsPanel -> SourceDefinitionRow / InlinePanel /
 * Btn / Pill -> lib/definitionSources -> useClient (real) -> the api-client -> fetch (seam).
 * External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified: the row action opens the panel and fetches only the cached definitions
 * route (never refresh); the row (kind pill, id, newest runnable version, versions with an
 * incompatible one muted and its reason on hover, "Imported as" link and the update pill); the
 * Start link (route per kind, disabled with each documented reason); the disabled-source line;
 * the never-fetched, failed and empty states; Close.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { DefinitionSourcesTab } from "./DefinitionSourcesTab";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});
const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
  usePathname: () => "/admin/system",
}));
process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

const API = "http://localhost:8000/api/admin/system/definition-sources";
const NOW = new Date().toISOString();

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function source(over: Record<string, unknown> = {}) {
  return {
    id: "src-1",
    display_name: "Acme mirror",
    base_url: "https://defs.acme.test/pub",
    enabled: true,
    has_token: false,
    fetched_at: NOW,
    fetch_error: null,
    definition_count: 2,
    created_at: NOW,
    updated_at: NOW,
    ...over,
  };
}

const v = (version: string, compatible = true) => ({
  version,
  compatible,
  reason: compatible ? null : "context_api_unsupported",
});

const SMB = {
  kind: "service",
  id: "smb-share",
  name: "SMB share",
  summary: "Read files from a share.",
  versions: [v("2.0.0", false), v("1.1.0"), v("1.0.0")],
  imported_as: [
    { server_id: "svc-9", display_name: "Shares", version: "1.0.0", update_available: "1.1.0" },
  ],
};
const TEXT = {
  kind: "workspace",
  id: "text-tools",
  name: "Text tools",
  summary: "",
  versions: [v("3.0.0", false)],
  imported_as: [],
};

function definitions(over: Record<string, unknown> = {}) {
  return {
    source_id: "src-1",
    enabled: true,
    fetched_at: NOW,
    fetch_error: null,
    definitions: [SMB, TEXT],
    ...over,
  };
}

async function open(list: unknown[], body: unknown) {
  fetchStub.mockImplementation(async (url: string, init: RequestInit = {}) => {
    const path = String(url).replace("http://localhost:8000", "");
    if (path === "/api/admin/system/definition-sources") return json(list);
    if (path.endsWith("/definitions")) return json(body);
    if (path.endsWith("/refresh") && init.method === "POST")
      return json(source({ fetched_at: new Date().toISOString() }));
    throw new Error(`unrouted ${init.method ?? "GET"} ${path}`);
  });
  localStorage.setItem("collhive_token", "test-token");
  render(
    <AuthProvider>
      <DefinitionSourcesTab />
    </AuthProvider>
  );
  const user = userEvent.setup();
  const row = await screen.findByTestId("definition-source-src-1");
  await user.click(within(row).getByRole("button", { name: "Definitions" }));
  return { user, panel: await screen.findByTestId("source-definitions-src-1") };
}

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
});

describe("Definitions panel of a source", () => {
  it("lists the definitions by kind then name, reading only the cached route", async () => {
    const { panel } = await open([source()], definitions());
    expect(screen.getByRole("region", { name: "Definitions in Acme mirror" })).toBeInTheDocument();
    expect(panel).toHaveTextContent(/As of /);
    const rows = within(panel).getAllByTestId(/^source-definition-/);
    // the server sorts by kind then name; the panel keeps that order
    expect(rows.map((r) => r.getAttribute("data-testid"))).toEqual([
      "source-definition-service-smb-share",
      "source-definition-workspace-text-tools",
    ]);
    expect(rows[0]).toHaveTextContent("SMB share");
    expect(rows[0]).toHaveTextContent("Service");
    expect(rows[0]).toHaveTextContent("smb-share");
    expect(rows[0]).toHaveTextContent("Read files from a share.");
    expect(rows[1]).toHaveTextContent("Workspace");
    expect(rows[1]).toHaveTextContent("no version this CollHive can run");
    const paths = fetchStub.mock.calls.map(([u, i]) => `${i?.method ?? "GET"} ${u}`);
    expect(paths.some((p) => p.includes("/refresh"))).toBe(false);
    expect(paths).toContain(`GET ${API}/src-1/definitions`);
  });

  it("shows the versions, mutes one this CollHive cannot run and names why on hover", async () => {
    const { panel } = await open([source()], definitions());
    const row = within(panel).getByTestId("source-definition-service-smb-share");
    expect(row).toHaveTextContent("1.1.0");
    expect(row).toHaveTextContent("2.0.0");
    expect(within(row).getByTestId("version-service-smb-share-2.0.0")).toHaveAttribute(
      "title",
      "Needs a newer CollHive"
    );
    expect(within(row).getByTestId("version-service-smb-share-1.1.0")).not.toHaveAttribute("title");
  });

  it("links the record it was imported as and shows the update pill", async () => {
    const { panel } = await open([source()], definitions());
    const row = within(panel).getByTestId("source-definition-service-smb-share");
    const link = within(row).getByRole("link", { name: "Shares" });
    expect(link).toHaveAttribute("href", "/admin/tools/services/svc-9");
    expect(row).toHaveTextContent("Imported as Shares (1.0.0)");
    expect(row).toHaveTextContent("Update available: 1.1.0");
    expect(
      within(within(panel).getByTestId("source-definition-workspace-text-tools")).queryByText(
        /Imported as/
      )
    ).not.toBeInTheDocument();
  });

  it("starts from a definition on the page of its kind, with the ids in the query", async () => {
    const { user, panel } = await open([source()], definitions());
    const row = within(panel).getByTestId("source-definition-service-smb-share");
    await user.click(within(row).getByRole("button", { name: "Start from this definition" }));
    expect(routerPush).toHaveBeenCalledWith("/admin/tools/services?start=src-1%3Asmb-share");
  });

  it("disables Start when no version runs here, saying why", async () => {
    const { panel } = await open([source()], definitions());
    const row = within(panel).getByTestId("source-definition-workspace-text-tools");
    expect(within(row).getByRole("button", { name: "Start from this definition" })).toBeDisabled();
    expect(row).toHaveTextContent("No version of this definition runs on this CollHive.");
  });

  it("a disabled source says so and disables Start with its reason", async () => {
    const { panel } = await open([source({ enabled: false })], definitions({ enabled: false }));
    expect(panel).toHaveTextContent(
      "This source is disabled: its definitions are listed but not offered in Start from a definition."
    );
    const row = within(panel).getByTestId("source-definition-service-smb-share");
    expect(within(row).getByRole("button", { name: "Start from this definition" })).toBeDisabled();
    expect(row).toHaveTextContent("Enable the source to start from its definitions.");
  });

  it("a never-fetched source offers Refresh, which reloads the panel", async () => {
    const { user, panel } = await open(
      [source({ fetched_at: null, definition_count: null })],
      definitions({ fetched_at: null, definitions: [] })
    );
    expect(panel).toHaveTextContent("This source has not been fetched yet.");
    await user.click(within(panel).getByRole("button", { name: "Refresh" }));
    await waitFor(() =>
      expect(
        fetchStub.mock.calls.filter(([u]) => String(u).endsWith("/src-1/definitions")).length
      ).toBe(2)
    );
  });

  it("a failed last fetch shows the error above what is still cached", async () => {
    const { panel } = await open(
      [source({ fetch_error: "The source did not answer in time." })],
      definitions({ fetch_error: "The source did not answer in time." })
    );
    expect(within(panel).getByRole("alert")).toHaveTextContent("did not answer in time");
    expect(within(panel).getAllByTestId(/^source-definition-/)).toHaveLength(2);
  });

  it("an empty catalogue says so, and Close removes the panel", async () => {
    const { user, panel } = await open([source()], definitions({ definitions: [] }));
    expect(panel).toHaveTextContent("This source offers no definitions.");
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByTestId("source-definitions-src-1")).not.toBeInTheDocument();
  });
});

describe("Definitions panel follows its row", () => {
  // A tiny stateful source: the row actions change it, the definitions route reflects it.
  async function openLive() {
    const state = { enabled: true, fetchError: null as string | null, failRefresh: false };
    fetchStub.mockImplementation(async (url: string, init: RequestInit = {}) => {
      const path = String(url).replace("http://localhost:8000", "");
      const row = () => source({ enabled: state.enabled, fetch_error: state.fetchError });
      if (path === "/api/admin/system/definition-sources") return json([row()]);
      if (path.endsWith("/definitions"))
        return json(definitions({ enabled: state.enabled, fetch_error: state.fetchError }));
      if (path.endsWith("/refresh")) {
        if (state.failRefresh) state.fetchError = "The source did not answer in time.";
        return json(row());
      }
      if (init.method === "PATCH") {
        state.enabled = JSON.parse(init.body as string).enabled;
        return json(row());
      }
      throw new Error(`unrouted ${init.method ?? "GET"} ${path}`);
    });
    localStorage.setItem("collhive_token", "test-token");
    render(
      <AuthProvider>
        <DefinitionSourcesTab />
      </AuthProvider>
    );
    const user = userEvent.setup();
    const row = await screen.findByTestId("definition-source-src-1");
    await user.click(within(row).getByRole("button", { name: "Definitions" }));
    const panel = await screen.findByTestId("source-definitions-src-1");
    return { user, state, row, panel };
  }

  it("shows the error of a failed Refresh in the panel", async () => {
    const { user, state, row, panel } = await openLive();
    expect(within(panel).queryByRole("alert")).not.toBeInTheDocument();
    state.failRefresh = true;
    await user.click(within(row).getByRole("button", { name: "Refresh" }));
    await waitFor(() =>
      expect(within(panel).getByRole("alert")).toHaveTextContent("did not answer in time")
    );
  });

  it("Disable turns Start off with the disabled line, and Enable turns it back on", async () => {
    const { user, row, panel } = await openLive();
    const startBtns = () =>
      within(panel).getAllByRole("button", { name: "Start from this definition" });
    expect(startBtns()[0]).toBeEnabled();
    await user.click(within(row).getByRole("button", { name: "Disable" }));
    await waitFor(() => expect(panel).toHaveTextContent("This source is disabled:"));
    expect(startBtns()[0]).toBeDisabled();
    expect(panel).toHaveTextContent("Enable the source to start from its definitions.");
    await user.click(within(row).getByRole("button", { name: "Enable" }));
    await waitFor(() => expect(panel).not.toHaveTextContent("This source is disabled:"));
    expect(startBtns()[0]).toBeEnabled();
  });
});
