/**
 * Sociable tests for a workspace's site list on `/admin/tools/environments/[id]`.
 *
 * Cluster: EnvironmentEditPageInner -> EnvironmentForm -> InternetAccessField (the three-state
 * control and the list editor) and EnvironmentBlockedSitesCard -> lib/networkAllowlist ->
 * useClient (real) -> fetch (seam). External seams mocked: fetch, next/navigation.
 *
 * Behaviour verified:
 *   1. Internet access is one control with three states; "Only these sites" shows the list editor,
 *      its help text and the "next sandbox" note; the other states show no list.
 *   2. An entry is checked as it is typed: a port or an IP address says why.
 *   3. Saving sends what was typed (the server canonicalises); choosing "Public web" sends null (which removes it).
 *   4. A server refusal lands under the entry it names.
 *   5. The Blocked sites card exists only with a list, shows host, count and last seen, says so
 *      when empty, and "Add to the list" is one save with the host added; an invalid host does
 *      nothing and says why.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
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

const ENV = {
  id: "env-1",
  display_name: "Browser",
  enabled: true,
  base_image: "debian:trixie-slim",
  packages: [],
  python_enabled: false,
  node_enabled: false,
  pip_packages: [],
  npm_packages: [],
  allow_install_scripts: false,
  internet_access: true,
  network_allowlist: null as string[] | null,
  exec_tool_enabled: true,
  idle_timeout_seconds: 900,
  max_lifetime_seconds: 7200,
  max_instances: 2,
  helper_max_count: 20,
  helper_max_bytes: 65536,
  tools: [],
  manifest_tool_names: ["session_start", "session_end", "exec"],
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

const BLOCKED = {
  list_set: true,
  sites: [
    {
      host: "fonts.example.org",
      count: 12,
      first_seen: "2026-12-01T10:00:00Z",
      last_seen: "2026-12-28T10:00:00Z",
      allowed_now: false,
    },
    {
      host: "cdn.example.com",
      count: 3,
      first_seen: "2026-12-01T10:00:00Z",
      last_seen: "2026-12-20T10:00:00Z",
      allowed_now: true,
    },
  ],
};

function route(
  env: Record<string, unknown>,
  patches: Record<string, unknown>[],
  opts: { refuse?: Record<string, unknown>; blocked?: unknown } = {}
) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (url.endsWith("/api/admin/system/sandbox-runners")) {
      return Promise.resolve(jsonResponse({ runners: [], implicit_default: null }));
    }
    if (url.endsWith("/env-1/blocked-sites")) {
      return Promise.resolve(jsonResponse(opts.blocked ?? { list_set: true, sites: [] }));
    }
    if (url.endsWith("/api/admin/tools/environments/env-1")) {
      if (method === "PATCH") {
        const body = JSON.parse(String(init?.body));
        patches.push(body);
        if (opts.refuse) return Promise.resolve(jsonResponse({ detail: opts.refuse }, 422));
        env = { ...env, ...body };
        return Promise.resolve(jsonResponse(env));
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

const sitesControl = () => screen.getByRole("radio", { name: "Only these sites" });

describe("Internet access with a site list", () => {
  it("is one control with three states and shows the list only for 'Only these sites'", async () => {
    route(ENV, []);
    renderPage();
    const group = await screen.findByRole("radiogroup", { name: "Internet access" });
    expect(
      within(group)
        .getAllByRole("radio")
        .map((r) => r.textContent)
    ).toEqual(["Off", "Public web", "Only these sites"]);
    expect(screen.getByRole("radio", { name: "Public web" })).toHaveAttribute(
      "aria-checked",
      "true"
    );
    expect(screen.queryByTestId("environment-sites")).toBeNull();

    const user = userEvent.setup();
    await user.click(sitesControl());
    const sites = screen.getByTestId("environment-sites");
    expect(sites).toHaveTextContent(
      /\*\.example\.com allows any one name in front of example\.com/
    );
    expect(screen.getByTestId("environment-sites-note")).toHaveTextContent(
      "applies to the next sandbox"
    );
    expect(screen.getByLabelText("Site 1")).toBeInTheDocument();

    await user.click(screen.getByRole("radio", { name: "Off" }));
    expect(screen.queryByTestId("environment-sites")).toBeNull();
  });

  it("checks an entry as it is typed and says why a port or an address is refused", async () => {
    route(ENV, []);
    renderPage();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("radio", { name: "Only these sites" }));
    await user.type(screen.getByLabelText("Site 1"), "example.com:443");
    expect(
      screen.getByText("A workspace reaches public sites only: use a host name, without a port.")
    ).toBeInTheDocument();
    await user.clear(screen.getByLabelText("Site 1"));
    await user.type(screen.getByLabelText("Site 1"), "203.0.113.5");
    expect(screen.getByText(/public sites only/)).toBeInTheDocument();
  });

  it("sends what was typed, one entry per row, and 'Public web' sends null", async () => {
    const patches: Record<string, unknown>[] = [];
    route(ENV, patches);
    renderPage();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("radio", { name: "Only these sites" }));
    await user.type(screen.getByLabelText("Site 1"), "Portal.Example.com");
    await user.click(screen.getByRole("button", { name: "Add site" }));
    await user.type(screen.getByLabelText("Site 2"), "*.CDN.example.com");
    await user.click(screen.getByRole("button", { name: /^Save/ }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toMatchObject({
      internet_access: true,
      network_allowlist: ["Portal.Example.com", "*.CDN.example.com"],
    });

    await user.click(screen.getByRole("radio", { name: "Public web" }));
    await user.click(screen.getByRole("button", { name: /^Save/ }));
    await waitFor(() => expect(patches).toHaveLength(2));
    expect(patches[1]).toMatchObject({ internet_access: true, network_allowlist: null });
  });

  it("will not save an empty list", async () => {
    const patches: Record<string, unknown>[] = [];
    route(ENV, patches);
    renderPage();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("radio", { name: "Only these sites" }));
    await user.click(screen.getByRole("button", { name: /^Save/ }));
    expect(patches).toHaveLength(0);
    expect(screen.getAllByText(/Enter a host name/).length).toBeGreaterThan(0);
  });

  it("puts a server refusal under the entry it names", async () => {
    route({ ...ENV, network_allowlist: ["a.example.com", "b.example.com"] }, [], {
      refuse: {
        code: "network_allowlist_invalid",
        field: "network_allowlist[1]",
        message: "b.example.com: refused by the server",
      },
    });
    renderPage();
    const user = userEvent.setup();
    await screen.findByLabelText("Site 2");
    await user.type(screen.getByLabelText("Site 1"), "x");
    await user.click(screen.getByRole("button", { name: /^Save/ }));
    expect(await screen.findByText("b.example.com: refused by the server")).toBeInTheDocument();
  });
});

describe("Blocked sites card", () => {
  it("is not there without a list", async () => {
    route(ENV, []);
    renderPage();
    await screen.findByRole("radiogroup", { name: "Internet access" });
    expect(screen.queryByText("Blocked sites")).toBeNull();
  });

  it("says so when nothing was blocked", async () => {
    route({ ...ENV, network_allowlist: ["example.com"] }, []);
    renderPage();
    expect(await screen.findByTestId("blocked-sites-empty")).toHaveTextContent(
      "No site has been blocked yet"
    );
  });

  it("lists the blocked hosts and adds one to the list with one save", async () => {
    const patches: Record<string, unknown>[] = [];
    route({ ...ENV, network_allowlist: ["example.com"] }, patches, { blocked: BLOCKED });
    renderPage();
    const table = await screen.findByRole("table", { name: "Blocked sites" });
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("fonts.example.org");
    expect(rows[1]).toHaveTextContent("12");
    expect(rows[2]).toHaveTextContent("On the list");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Add fonts.example.org to the list" }));
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({ network_allowlist: ["example.com", "fonts.example.org"] });
  });

  it("appends to the list as it is now, not the one on screen", async () => {
    const patches: Record<string, unknown>[] = [];
    route({ ...ENV, network_allowlist: ["example.com"] }, patches, { blocked: BLOCKED });
    renderPage();
    const button = await screen.findByRole("button", { name: "Add fonts.example.org to the list" });
    // Meanwhile someone else added a site.
    route({ ...ENV, network_allowlist: ["example.com", "other.example.com"] }, patches, {
      blocked: BLOCKED,
    });
    await userEvent.setup().click(button);
    await waitFor(() => expect(patches).toHaveLength(1));
    expect(patches[0]).toEqual({
      network_allowlist: ["example.com", "other.example.com", "fonts.example.org"],
    });
  });

  it("adds nothing when the list was removed meanwhile", async () => {
    const patches: Record<string, unknown>[] = [];
    route({ ...ENV, network_allowlist: ["example.com"] }, patches, { blocked: BLOCKED });
    renderPage();
    const button = await screen.findByRole("button", { name: "Add fonts.example.org to the list" });
    route({ ...ENV, network_allowlist: null }, patches, { blocked: BLOCKED });
    await userEvent.setup().click(button);
    // The page takes the current workspace: no list, so no card, and nothing was patched.
    await waitFor(() => expect(screen.queryByText("Blocked sites")).toBeNull());
    expect(patches).toHaveLength(0);
  });

  it("does nothing for a host that cannot be an entry, and says why", async () => {
    const patches: Record<string, unknown>[] = [];
    route({ ...ENV, network_allowlist: ["example.com"] }, patches, {
      blocked: {
        list_set: true,
        sites: [{ ...BLOCKED.sites[0], host: "bad_host:1" }],
      },
    });
    renderPage();
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Add bad_host:1 to the list" }));
    expect(await screen.findByTestId("blocked-site-problem")).toHaveTextContent(
      "bad_host:1 cannot be added: A workspace reaches public sites only"
    );
    expect(patches).toHaveLength(0);
  });
});
