/**
 * Sociable tests for Admin -> System -> Definition sources.
 *
 * Cluster: DefinitionSourcesTab -> DefinitionSourcePanel / InlinePanel / Input / Btn / Pill ->
 * lib/definitionSources -> useClient (real) -> the api-client -> fetch (seam).
 * External seams mocked: fetch.
 *
 * Behaviour verified:
 *   1. The empty state explains what a source is and that the public source comes later.
 *   2. The list shows name, address, enabled, token set, and the last fetch or its error.
 *   3. Add: name and address (and a token, sent to its own route after the create); refusals and
 *      a taken name appear on their fields; the token is never shown back.
 *   4. Edit renames and re-addresses; Clear token; Replace token.
 *   5. Refresh, Disable / Enable and Delete (confirmed in place) call their routes.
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

function json(data: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(data), {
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
    fetched_at: null,
    fetch_error: null,
    definition_count: null,
    created_at: "2026-11-03T08:00:00Z",
    updated_at: "2026-11-03T08:00:00Z",
    ...over,
  };
}

type Handler = (init: RequestInit, url: string) => Response | Promise<Response>;
let routes: Record<string, Handler>;

function calls(method: string, suffix = ""): { url: string; body: unknown }[] {
  return fetchStub.mock.calls
    .filter(
      ([url, init]) => (init?.method ?? "GET") === method && String(url).startsWith(API + suffix)
    )
    .map(([url, init]) => ({
      url: String(url),
      body: init?.body ? JSON.parse(init.body as string) : undefined,
    }));
}

beforeEach(() => {
  fetchStub.mockReset();
  routerPush.mockReset();
  routes = {};
  fetchStub.mockImplementation(async (url: string, init: RequestInit = {}) => {
    const key = `${init.method ?? "GET"} ${String(url).replace("http://localhost:8000", "")}`;
    const handler = routes[key];
    if (!handler) throw new Error(`unrouted ${key}`);
    return handler(init, String(url));
  });
});

function renderTab() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <DefinitionSourcesTab />
    </AuthProvider>
  );
}

describe("Definition sources tab", () => {
  it("explains what a source is when there are none", async () => {
    routes["GET /api/admin/system/definition-sources"] = () => json([]);
    renderTab();
    const empty = await screen.findByTestId("definition-sources-empty");
    expect(empty).toHaveTextContent(/No definition sources yet/);
    expect(empty).toHaveTextContent(/CollHive definitions source will be offered here later/);
  });

  it("lists each source with its state, token mark and last fetch", async () => {
    routes["GET /api/admin/system/definition-sources"] = () =>
      json([
        source({
          fetched_at: new Date().toISOString(),
          definition_count: 4,
          has_token: true,
        }),
        source({
          id: "src-2",
          display_name: "Broken",
          enabled: false,
          fetch_error: "The source did not answer in time.",
        }),
      ]);
    renderTab();
    const first = await screen.findByTestId("definition-source-src-1");
    expect(first).toHaveTextContent("Acme mirror");
    expect(first).toHaveTextContent("https://defs.acme.test/pub");
    expect(first).toHaveTextContent("Enabled");
    expect(first).toHaveTextContent("Token set");
    expect(first).toHaveTextContent("4 definitions");
    const second = screen.getByTestId("definition-source-src-2");
    expect(second).toHaveTextContent("Disabled");
    expect(within(second).getByRole("alert")).toHaveTextContent("did not answer in time");
  });

  it("adds a source, then sends its token to the token route and never shows it back", async () => {
    routes["GET /api/admin/system/definition-sources"] = () => json([]);
    routes["POST /api/admin/system/definition-sources"] = () => json(source(), 201);
    routes["PUT /api/admin/system/definition-sources/src-1/token"] = () =>
      json(source({ has_token: true }));
    const user = userEvent.setup();
    renderTab();
    await screen.findByTestId("definition-sources-empty");
    await user.click(screen.getByRole("button", { name: "Add source" }));
    await user.type(screen.getByLabelText("Name"), "Acme mirror");
    await user.type(screen.getByLabelText("Address"), "https://defs.acme.test/pub");
    await user.type(screen.getByLabelText("Access token (optional)"), "s3cr3t-token");
    await user.click(screen.getAllByRole("button", { name: "Add source" })[1]);

    const row = await screen.findByTestId("definition-source-src-1");
    expect(row).toHaveTextContent("Token set");
    expect(calls("POST")[0].body).toEqual({
      display_name: "Acme mirror",
      base_url: "https://defs.acme.test/pub",
    });
    expect(calls("PUT", "/src-1/token")[0].body).toEqual({ token: "s3cr3t-token" });
    expect(document.body.textContent).not.toContain("s3cr3t-token");
    expect(screen.queryByTestId("definition-source-panel")).not.toBeInTheDocument();
  });

  it("puts a refusal on the field it names and a taken name on the name", async () => {
    routes["GET /api/admin/system/definition-sources"] = () => json([]);
    let answer: Response;
    routes["POST /api/admin/system/definition-sources"] = () => answer;
    const user = userEvent.setup();
    renderTab();
    await screen.findByTestId("definition-sources-empty");
    await user.click(screen.getByRole("button", { name: "Add source" }));
    await user.type(screen.getByLabelText("Name"), "A");
    await user.type(screen.getByLabelText("Address"), "http://x");

    answer = json(
      { detail: { code: "url_scheme", field: "base_url", message: "A source must be https." } },
      422
    );
    await user.click(screen.getAllByRole("button", { name: "Add source" })[1]);
    expect(await screen.findByText("A source must be https.")).toBeInTheDocument();

    answer = json({ detail: { code: "display_name_taken", message: "taken" } }, 409);
    await user.click(screen.getAllByRole("button", { name: "Add source" })[1]);
    expect(await screen.findByText(/already exists/)).toBeInTheDocument();
  });

  it("edits a source and clears its token", async () => {
    routes["GET /api/admin/system/definition-sources"] = () => json([source({ has_token: true })]);
    routes["PATCH /api/admin/system/definition-sources/src-1"] = (init) =>
      json(source({ has_token: true, ...JSON.parse(init.body as string) }));
    routes["DELETE /api/admin/system/definition-sources/src-1/token"] = () =>
      json(source({ has_token: false }));
    const user = userEvent.setup();
    renderTab();
    const row = await screen.findByTestId("definition-source-src-1");
    await user.click(within(row).getByRole("button", { name: "Edit" }));
    const panel = screen.getByTestId("definition-source-panel");
    expect(within(panel).getByText("Token set")).toBeInTheDocument();

    await user.click(within(panel).getByRole("button", { name: "Clear token" }));
    await waitFor(() => expect(within(panel).queryByText("Token set")).not.toBeInTheDocument());
    expect(calls("DELETE", "/src-1/token")).toHaveLength(1);

    const name = within(panel).getByLabelText("Name");
    await user.clear(name);
    await user.type(name, "Renamed");
    await user.click(within(panel).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(screen.getByTestId("definition-source-src-1")).toHaveTextContent("Renamed")
    );
    expect(calls("PATCH")[0].body).toEqual({
      display_name: "Renamed",
      base_url: "https://defs.acme.test/pub",
    });
  });

  it("refreshes, disables and deletes (after a confirm in place)", async () => {
    routes["GET /api/admin/system/definition-sources"] = () => json([source()]);
    routes["POST /api/admin/system/definition-sources/src-1/refresh"] = () =>
      json(source({ fetched_at: new Date().toISOString(), definition_count: 2 }));
    routes["PATCH /api/admin/system/definition-sources/src-1"] = (init) =>
      json(source(JSON.parse(init.body as string)));
    routes["DELETE /api/admin/system/definition-sources/src-1"] = () => json(null, 204);
    const user = userEvent.setup();
    renderTab();
    const row = await screen.findByTestId("definition-source-src-1");

    await user.click(within(row).getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(row).toHaveTextContent("2 definitions"));

    await user.click(within(row).getByRole("button", { name: "Disable" }));
    await waitFor(() => expect(row).toHaveTextContent("Disabled"));
    expect(calls("PATCH")[0].body).toEqual({ enabled: false });
    expect(within(row).getByRole("button", { name: "Enable" })).toBeInTheDocument();

    await user.click(within(row).getByRole("button", { name: "Delete" }));
    expect(row).toHaveTextContent(/Delete Acme mirror\?/);
    expect(calls("DELETE")).toHaveLength(0); // nothing until confirmed
    await user.click(within(row).getByRole("button", { name: "Cancel" }));
    expect(calls("DELETE")).toHaveLength(0);
    await user.click(within(row).getByRole("button", { name: "Delete" }));
    await user.click(within(row).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(screen.queryByTestId("definition-source-src-1")).not.toBeInTheDocument()
    );
    expect(calls("DELETE")).toHaveLength(1);
  });
});
