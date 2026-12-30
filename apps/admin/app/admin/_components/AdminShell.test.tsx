/**
 * Sociable tests for the AdminShell route guard.
 *
 * AdminShell is the client-side admin chrome (sidebar nav, auth guard,
 * Studio Assistant panel) split out of app/admin/layout.tsx in issue
 * that file is now a plain Server Component (no hooks, nothing to
 * test here) that just renders <AdminShell>{children}</AdminShell>; the
 * split itself is what lets a notFound() thrown by a nested Server
 * Component page set the response's HTTP status, which the real routing
 * behaviour is proven live by apps/admin/e2e/not-found-inside-shell.spec.ts,
 * not by this file — see AdminShell.tsx's header comment for the full
 * diagnosis. These tests exercise AdminShell directly, the same way they
 * exercised the old AdminLayout before the split.
 *
 * External seams mocked:
 *   - next/navigation  (usePathname, useRouter) — Next.js router is a true
 *     browser-navigation seam; replaced with controlled stubs.
 *   - AgentPanel       — uses a WebSocket internally; replaced with a stand-in.
 *   - @/lib/client     — useCurrentAdmin.ts's `getMe()` call is a real HTTP
 *     fetch; replaced with a controllable
 *     stub so the account-block tests can assert on a real vs. not-yet-
 *     loaded profile without a live backend.
 *
 * Everything else — AuthProvider (with `ready` flag), the guard logic — runs real.
 *
 * Note on React 19 + @testing-library/react: effects flush synchronously during
 * render(), so the loading-state branch (ready=false) is not observable in tests.
 * We test the post-mount (ready=true) guard decisions instead.
 */
import { act, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";

// ── Mock next/navigation ──────────────────────────────────────────────────────
const mockPush = vi.fn();
vi.mock("next/navigation", () => ({
  usePathname: vi.fn(() => "/admin"),
  useRouter: vi.fn(() => ({ push: mockPush })),
}));

// ── Mock AgentPanel (WebSocket seam) ─────────────────────────────────────────
vi.mock("./AgentPanel", () => ({
  AgentPanel: () => <div data-testid="agent-panel" />,
}));

// ── Mock @/lib/client (getMe() is a real HTTP call) ──────────────────────────
// Default: resolves to a plain, generic profile so every OTHER describe
// block in this file (route guard, sidebar nav, top bar) — none of which
// care about the account block's identity — gets a stable, harmless
// resolution rather than an unconfigured mock throwing on `.then`. The
// account-block describe below overrides this per test.
const DEFAULT_ME = {
  id: "u0",
  email: "admin@example.com",
  display_name: "Test Admin",
  active: true,
  role: "admin",
  last_seen_at: null,
  created_at: "2026-01-01T00:00:00Z",
};
const mockGetMe = vi.fn(() => Promise.resolve(DEFAULT_ME));
// A STABLE object — the real useClient() is memoized (useMemo, see
// lib/client.ts's own header comment on why); a fresh object literal on
// every render here would make useCurrentAdmin's `[client, token]` effect
// dependency change every render too, since object identity, not shape, is
// what a dependency array compares — an infinite effect loop, not a mock
// bug. Caught by this test file itself going red with every test timing out.
const mockClient = { getMe: mockGetMe };
vi.mock("@/lib/client", () => ({
  useClient: () => mockClient,
}));

// Import after mocks so vi.mock hoisting applies.
import { usePathname } from "next/navigation";
import { AdminShell, agentWidthCss } from "./AdminShell";
import { PageHeader } from "./PageHeader";

// Helper: wrap with real AuthProvider and render the shell with given pathname.
function renderLayout(pathname: string, storageToken?: string) {
  if (storageToken !== undefined) {
    localStorage.setItem("collhive_token", storageToken);
  } else {
    localStorage.removeItem("collhive_token");
  }
  vi.mocked(usePathname).mockReturnValue(pathname);
  return render(
    <AuthProvider>
      <AdminShell>
        <div data-testid="page-content">Page</div>
      </AdminShell>
    </AuthProvider>
  );
}

describe("AdminShell route guard", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
  });

  it("redirects to /admin/login when ready and no token (guarded route)", async () => {
    renderLayout("/admin");
    await act(async () => {});
    expect(mockPush).toHaveBeenCalledWith("/admin/login");
  });

  it("does NOT redirect when ready and a real token is present", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});
    expect(mockPush).not.toHaveBeenCalled();
    expect(screen.getByTestId("page-content")).toBeInTheDocument();
  });

  it("does NOT redirect when token is the dev-bypass sentinel", async () => {
    renderLayout("/admin", "dev");
    await act(async () => {});
    expect(mockPush).not.toHaveBeenCalled();
    expect(screen.getByTestId("page-content")).toBeInTheDocument();
  });

  it("does NOT redirect on the login route even with no token (unguarded)", async () => {
    renderLayout("/admin/login");
    await act(async () => {});
    expect(mockPush).not.toHaveBeenCalled();
  });

  it("renders children on the login route without a token (no redirect loop)", async () => {
    renderLayout("/admin/login");
    await act(async () => {});
    expect(screen.getByTestId("page-content")).toBeInTheDocument();
  });

  it("does NOT redirect on the setup-link route even with no token (unguarded)", async () => {
    renderLayout("/admin/setup/some-token-value");
    await act(async () => {});
    expect(mockPush).not.toHaveBeenCalled();
    expect(screen.getByTestId("page-content")).toBeInTheDocument();
  });
});

describe("AdminShell signed-out pages show only their card", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
  });

  it.each([
    "/admin/login",
    "/admin/setup/some-token-value",
  ])("%s has no sidebar, top bar or Assistant (the Assistant panel is not mounted; the socket is already refused without a token)", async (path) => {
    renderLayout(path);
    await act(async () => {});
    expect(screen.getByTestId("page-content")).toBeInTheDocument();
    expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
    expect(screen.queryByTestId("topbar-breadcrumb")).not.toBeInTheDocument();
    expect(screen.queryByTestId("agent-panel")).not.toBeInTheDocument();
    expect(screen.queryByText("Studio Assistant")).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/assistant panel/i)).not.toBeInTheDocument();
    expect(screen.getByRole("main")).toHaveStyle({ marginRight: "env(safe-area-inset-right)" });
  });

  it("a signed-in page still has the sidebar, top bar and Assistant", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});
    expect(screen.getByRole("navigation")).toBeInTheDocument();
    expect(screen.getByTestId("topbar-breadcrumb")).toBeInTheDocument();
    expect(screen.getByTestId("agent-panel")).toBeInTheDocument();
  });
});

describe("AdminShell unguarded route matching is exact", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
  });

  it.each([
    "/admin/login",
    "/admin/login/",
    "/admin/setup/some-token-value",
  ])("%s counts as unguarded (no redirect, no chrome)", async (path) => {
    renderLayout(path);
    await act(async () => {});
    expect(mockPush).not.toHaveBeenCalled();
    expect(screen.queryByRole("navigation")).not.toBeInTheDocument();
  });

  it.each([
    "/admin/loginfoo",
    "/admin/setupfoo",
  ])("%s is a guarded route: chrome inside, signed-in admin keeps the full shell", async (path) => {
    renderLayout(path, "my-valid-token");
    await act(async () => {});
    expect(screen.getByRole("navigation")).toBeInTheDocument();
    expect(screen.getByTestId("agent-panel")).toBeInTheDocument();
  });

  it("/admin/loginfoo with no token redirects to the login page", async () => {
    renderLayout("/admin/loginfoo");
    await act(async () => {});
    expect(mockPush).toHaveBeenCalledWith("/admin/login");
  });
});

describe("AdminShell sidebar navigation", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
  });

  it("renders the five group headings, and none for the ungrouped Overview item", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    // Group headings render as a `<div>` — `{ selector: "div" }` keeps the
    // match on the heading itself, never a nav link's `<span>` label.
    for (const heading of ["Workforce", "Access", "Intelligence", "Governance", "Settings"]) {
      expect(screen.getByText(heading, { selector: "div" })).toBeInTheDocument();
    }
    // "Overview" itself must not double as a spurious group heading string.
    expect(screen.queryByText("Overview", { selector: "div" })).not.toBeInTheDocument();
  });

  it("renders no Access page link — the page was removed — and no RBAC-labeled link", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(screen.queryByRole("link", { name: "Access" })).not.toBeInTheDocument();
    expect(document.querySelector('a[href^="/admin/access"]')).not.toBeInTheDocument();
    expect(document.querySelector('[data-agent-id="nav-access"]')).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /rbac/i })).not.toBeInTheDocument();
    // The Access nav GROUP stays, holding the pages that replaced it.
    expect(screen.getByRole("link", { name: "Users" })).toHaveAttribute("href", "/admin/users");
    expect(screen.getByRole("link", { name: "Security profiles" })).toHaveAttribute(
      "href",
      "/admin/security-profiles"
    );
  });

  it("renders a Personas link at /admin/personas", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    const personasLink = screen.getByRole("link", { name: "Personas" });
    expect(personasLink).toHaveAttribute("href", "/admin/personas");
  });

  it("does not render a standalone Skills nav entry (folded into an Automations tab)", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(screen.queryByRole("link", { name: "Skills" })).not.toBeInTheDocument();
  });

  it("highlights the Users nav item as active on /admin/users", async () => {
    renderLayout("/admin/users", "my-valid-token");
    await act(async () => {});

    const accessLink = screen.getByRole("link", { name: "Users" });
    // --color-accent-text, not the accent FILL (--color-warm-authority) —
    // the fill is for backgrounds/washes, not literal foreground colour
    // (the active nav item uses the accent text colour). Byte-identical
    // to the fill in dark today, but a real light-theme fix (see
    // ThemeSwitch.tsx's own comment on the same substitution).
    expect(accessLink).toHaveStyle({ color: "var(--color-accent-text)" });
  });

  // Each group is a labelled role="group" (aria-labelledby -> the heading's
  // own id), so it has an accessible name testing-library can query by —
  // this is what actually pins WHICH items sit under WHICH heading. Without
  // it, "the four headings render" + "Skills sits before Automations" can
  // all stay green while an item is in the wrong group entirely (moving Access from Workforce into
  // Settings leaves every other assertion passing).
  function linkNamesInGroup(groupName: string): string[] {
    const group = screen.getByRole("group", { name: groupName });
    return within(group)
      .getAllByRole("link")
      .map((link) => link.textContent?.trim() ?? "");
  }

  it("puts exactly Personas, Automations in Workforce (Skills folded into an Automations tab; regrouped)", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(linkNamesInGroup("Workforce")).toEqual(["Personas", "Automations"]);
  });

  it("puts exactly Tools, Users, Groups, Security profiles in Access (Groups added; one Tools item replaced MCP Servers + Environments, split out of Workforce, Users added; Security profiles added; the Access page removed)", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(linkNamesInGroup("Access")).toEqual(["Tools", "Users", "Groups", "Security profiles"]);
  });

  it.each([
    "/admin/tools/mcp-servers",
    "/admin/tools/mcp-servers/new",
    "/admin/tools/environments",
    "/admin/tools/environments/sandboxes",
    "/admin/tools/environments/env-1",
  ])("marks the single Tools nav item active on %s", async (path) => {
    renderLayout(path, "my-valid-token");
    await act(async () => {});

    expect(document.querySelector('[data-agent-id="nav-tools"]')).toBeInTheDocument();
    // The breadcrumb resolves its segment through the same active-prefix
    // rule as the highlighted nav item.
    expect(screen.getByTestId("topbar-breadcrumb")).toHaveTextContent("Tools");
    expect(document.querySelector('[data-agent-id="nav-mcp-servers"]')).not.toBeInTheDocument();
    expect(document.querySelector('[data-agent-id="nav-environments"]')).not.toBeInTheDocument();
  });

  it("puts exactly Providers, Models in Intelligence", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(linkNamesInGroup("Intelligence")).toEqual(["Providers", "Models"]);
  });

  it("puts exactly Audit Logs in Governance", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(linkNamesInGroup("Governance")).toEqual(["Audit Logs"]);
  });

  it("puts exactly Branding, System in Settings", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(linkNamesInGroup("Settings")).toEqual(["Branding", "System"]);
  });

  it("lists Activity right under Overview, and only Activity is active on /admin/activity", async () => {
    renderLayout("/admin/activity", "my-valid-token");
    await act(async () => {});

    const activity = screen.getByRole("link", { name: "Activity" });
    expect(activity).toHaveAttribute("href", "/admin/activity");
    expect(activity.closest("[aria-labelledby]")).toBeNull();
    const links = screen.getAllByRole("link").map((l) => l.textContent);
    expect(links.indexOf("Activity")).toBe(links.indexOf("Overview") + 1);
    expect(activity).toHaveStyle({ color: "var(--color-accent-text)" });
    expect(screen.getByRole("link", { name: "Overview" })).toHaveStyle({
      color: "var(--color-text-secondary)",
    });
    expect(screen.getByTestId("topbar-breadcrumb")).toHaveTextContent("Activity");
  });

  it("marks Overview, not Activity, active on /admin", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(screen.getByRole("link", { name: "Overview" })).toHaveStyle({
      color: "var(--color-accent-text)",
    });
    expect(screen.getByRole("link", { name: "Activity" })).toHaveStyle({
      color: "var(--color-text-secondary)",
    });
  });

  it("keeps Overview outside every labelled group", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    const overviewLink = screen.getByRole("link", { name: "Overview" });
    expect(overviewLink.closest("[aria-labelledby]")).toBeNull();
  });

  it("hides group headings entirely when the sidebar is collapsed", async () => {
    localStorage.setItem("admin_nav_collapsed", "1");
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    for (const heading of ["Workforce", "Access", "Intelligence", "Governance", "Settings"]) {
      expect(screen.queryByText(heading)).not.toBeInTheDocument();
    }
    // The links themselves are still there, icon-only (no visible label text).
    expect(document.querySelector('[data-agent-id="nav-users"]')).toBeInTheDocument();
  });
});

describe("AdminShell top bar (breadcrumb, dev-bypass pill, assistant toggle)", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
  });

  it("shows the active nav item's label as the breadcrumb", async () => {
    renderLayout("/admin/users", "my-valid-token");
    await act(async () => {});

    expect(screen.getByTestId("topbar-breadcrumb")).toHaveTextContent("Users");
  });

  it("shows Overview as the breadcrumb at the bare /admin route", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(screen.getByTestId("topbar-breadcrumb")).toHaveTextContent("Overview");
  });

  it("folds the dev-bypass banner into the top bar, keeping its exact text, only for the dev sentinel token", async () => {
    renderLayout("/admin", "dev");
    await act(async () => {});

    expect(
      screen.getByText("DEV AUTH BYPASS — not connected to a real identity provider")
    ).toBeInTheDocument();
  });

  it("does not render the dev-bypass banner for a real token", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(
      screen.queryByText("DEV AUTH BYPASS — not connected to a real identity provider")
    ).not.toBeInTheDocument();
  });

  it("toggles the assistant panel from the top bar's assistant-toggle button", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    const toggle = document.querySelector('[data-agent-id="assistant-toggle"]');
    expect(toggle).toBeInTheDocument();
    expect(toggle).toHaveAttribute("aria-pressed", "true");

    await act(async () => {
      (toggle as HTMLButtonElement).click();
    });

    expect(toggle).toHaveAttribute("aria-pressed", "false");
  });

  it("names the assistant panel 'Studio Assistant' in its header", async () => {
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(screen.getByText("Studio Assistant")).toBeInTheDocument();
    expect(screen.queryByText(/Admin MCP Assistant/)).toBeNull();
  });
});

describe("AdminShell two-level breadcrumb (driven by the current page's own PageHeader title, no per-page wiring)", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
  });

  function renderLayoutWithChildren(pathname: string, children: React.ReactNode) {
    localStorage.setItem("collhive_token", "my-valid-token");
    vi.mocked(usePathname).mockReturnValue(pathname);
    return render(
      <AuthProvider>
        <AdminShell>{children}</AdminShell>
      </AuthProvider>
    );
  }

  it("shows a second level when the current page's PageHeader title differs from the route", async () => {
    renderLayoutWithChildren("/admin/users/new", <PageHeader title="New user" />);
    await act(async () => {});

    const breadcrumb = screen.getByTestId("topbar-breadcrumb");
    expect(breadcrumb).toHaveTextContent("Users");
    expect(breadcrumb).toHaveTextContent("New user");
    // The top nav item is the plain (non-bold) segment; the page's own
    // title is the bold one — matches the design's own multi-level
    // breadcrumb.
    expect(within(breadcrumb).getByText("New user").tagName).toBe("B");
  });

  it("the non-terminal breadcrumb segment is a real link back to the section's list route", async () => {
    renderLayoutWithChildren("/admin/users/new", <PageHeader title="New user" />);
    await act(async () => {});

    const breadcrumb = screen.getByTestId("topbar-breadcrumb");
    const link = within(breadcrumb).getByRole("link", { name: "Users" });
    expect(link).toHaveAttribute("href", "/admin/users");
    // The terminal segment (the current page's own title) is NOT a link —
    // there's nowhere further back to go from the page you're already on.
    expect(within(breadcrumb).queryByRole("link", { name: "New user" })).not.toBeInTheDocument();
  });

  it("the Automations breadcrumb's non-terminal segment links to the WORKFLOWS tab on /admin/automations/workflows/new, not the nav item's own default (Blocks)", async () => {
    // "Automations" is the one nav item whose `href` (its own default —
    // /admin/automations/blocks) is narrower than its `activePrefix`
    // (/admin/automations, covering all three tabs). Before this fix,
    // the breadcrumb link on EVERY automations sub-page always pointed
    // at `href` — silently sending the admin to Blocks regardless of
    // which tab they were actually under.
    renderLayoutWithChildren(
      "/admin/automations/workflows/new",
      <PageHeader title="New Blueprint" />
    );
    await act(async () => {});

    const breadcrumb = screen.getByTestId("topbar-breadcrumb");
    const link = within(breadcrumb).getByRole("link", { name: "Automations" });
    expect(link).toHaveAttribute("href", "/admin/automations/workflows");
  });

  it("the Automations breadcrumb's non-terminal segment still links to Blocks on /admin/automations/blocks/[id]/edit — the unaffected, already-correct case", async () => {
    renderLayoutWithChildren(
      "/admin/automations/blocks/abc/edit",
      <PageHeader title="My AI Step" />
    );
    await act(async () => {});

    const breadcrumb = screen.getByTestId("topbar-breadcrumb");
    const link = within(breadcrumb).getByRole("link", { name: "Automations" });
    expect(link).toHaveAttribute("href", "/admin/automations/blocks");
  });

  it("stays single-level on the nav item's own top-level route, even though that page ALSO renders a PageHeader with a matching title", async () => {
    renderLayoutWithChildren("/admin/personas", <PageHeader title="Personas" />);
    await act(async () => {});

    const breadcrumb = screen.getByTestId("topbar-breadcrumb");
    expect(breadcrumb).toHaveTextContent("Personas");
    // Not "Personas / Personas" — exactly one occurrence of the word.
    expect(breadcrumb.textContent?.split("Personas").length).toBe(2);
  });

  it("stays single-level on a route whose page renders no PageHeader at all", async () => {
    renderLayoutWithChildren(
      "/admin/tools/mcp-servers/local/abc/edit",
      <div>Edit local server</div>
    );
    await act(async () => {});

    // /admin/tools/mcp-servers/local/abc/edit matches the "Tools" nav
    // item's activePrefix but not its own href — the second level would
    // show here IF this page published a title. This particular
    // component doesn't (a plain <div>, standing in for any route that
    // hasn't been migrated onto PageHeader yet), so nothing was
    // published for this route and the breadcrumb falls back to one
    // level.
    const breadcrumb = screen.getByTestId("topbar-breadcrumb");
    expect(breadcrumb).toHaveTextContent("Tools");
    expect(breadcrumb.querySelectorAll("b")).toHaveLength(1);
  });

  // The next two cases render a SYNTHETIC `<PageHeader title="…">` stand-in
  // at these routes, exactly like every other case in this describe block
  // — they pin the breadcrumb MECHANISM (does AdminShell resolve the right
  // nav item and render two levels) for these two routes' exact
  // `activePrefix` values, matching the two
  // real pages migrated to the top-bar breadcrumb. They do NOT render the real page component, so they
  // are not proof the real page still publishes that exact title; that
  // assurance lives in each page's own test file
  // (`LocalServerEditPageInner.test.tsx`'s/`PersonaNewPageInner.test.tsx`'s
  // own "publishes '…' as its PageHeader title" case), not here.
  it("shows a second level for /admin/tools/mcp-servers/local/[id]/edit's activePrefix", async () => {
    renderLayoutWithChildren(
      "/admin/tools/mcp-servers/local/abc/edit",
      <PageHeader title="Edit Local MCP Server" />
    );
    await act(async () => {});
    const breadcrumb = screen.getByTestId("topbar-breadcrumb");
    expect(breadcrumb).toHaveTextContent("Tools");
    expect(breadcrumb).toHaveTextContent("Edit Local MCP Server");
  });

  it("shows a second level for /admin/personas/new's activePrefix", async () => {
    renderLayoutWithChildren("/admin/personas/new", <PageHeader title="New persona" />);
    await act(async () => {});
    const breadcrumb = screen.getByTestId("topbar-breadcrumb");
    expect(breadcrumb).toHaveTextContent("Personas");
    expect(breadcrumb).toHaveTextContent("New persona");
  });

  it("top-level routes stay single-level even on the design — the design's own two-level crumb there is the NAV GROUP label, which this shell does not model (a deliberate deviation)", async () => {
    // /admin/users itself: the designs draw "Access / Users" (the ACCESS
    // *group* heading, then the "Users" nav item) — this shell's
    // breadcrumb only ever tracks the active NAV ITEM's own label, never
    // its group, so a top-level page reads as one segment ("Users"),
    // not the design's two.
    renderLayoutWithChildren("/admin/users", <PageHeader title="Users" />);
    await act(async () => {});
    const breadcrumb = screen.getByTestId("topbar-breadcrumb");
    expect(breadcrumb).toHaveTextContent("Users");
    expect(breadcrumb.querySelectorAll("b")).toHaveLength(1);
  });

  it("drops the second level again after navigating to a route with no PageHeader (the stale-entry guard)", async () => {
    const { rerender } = renderLayoutWithChildren(
      "/admin/users/new",
      <PageHeader title="New user" />
    );
    await act(async () => {});
    expect(screen.getByTestId("topbar-breadcrumb")).toHaveTextContent("New user");

    vi.mocked(usePathname).mockReturnValue("/admin/users");
    await act(async () => {
      rerender(
        <AuthProvider>
          <AdminShell>
            <div data-testid="page-content">Users</div>
          </AdminShell>
        </AuthProvider>
      );
    });

    const breadcrumb = screen.getByTestId("topbar-breadcrumb");
    expect(breadcrumb).toHaveTextContent("Users");
    expect(breadcrumb).not.toHaveTextContent("New user");
  });
});

describe("AdminShell account block (name, role, Sign out, ThemeSwitch; GET /api/me)", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
    mockGetMe.mockClear();
    mockGetMe.mockImplementation(() => Promise.resolve(DEFAULT_ME));
  });

  it("shows the real GET /api/me profile — name and role, never a fabricated 'Admin'", async () => {
    mockGetMe.mockImplementationOnce(() =>
      Promise.resolve({
        id: "u1",
        email: "dev@collhive.local",
        display_name: "Dev Admin",
        active: true,
        role: "admin",
        last_seen_at: null,
        created_at: "2026-01-01T00:00:00Z",
      })
    );
    renderLayout("/admin", "dev");
    await act(async () => {});

    expect(await screen.findByText("Dev Admin")).toBeInTheDocument();
    expect(screen.getByText("Admin")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
    expect(screen.getByRole("group", { name: "Theme" })).toBeInTheDocument();
    expect(mockGetMe).toHaveBeenCalled();
  });

  it("falls back to a loading shape (never a fabricated identity) before GET /api/me resolves", async () => {
    // A pending promise — /api/me hasn't answered yet.
    mockGetMe.mockImplementationOnce(() => new Promise(() => {}));
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(screen.getByText("Signed in")).toBeInTheDocument();
    // No role pill at all while unknown — not a placeholder like "Admin".
    expect(screen.queryByText("Admin")).not.toBeInTheDocument();
  });

  it("falls back to the same loading shape, not a fabricated identity, when GET /api/me fails", async () => {
    mockGetMe.mockImplementationOnce(() => Promise.reject(new Error("network error")));
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});

    expect(screen.getByText("Signed in")).toBeInTheDocument();
    expect(screen.queryByText("Admin")).not.toBeInTheDocument();
  });
});

describe("AdminShell assistant panel width and the right safe-area inset", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  function panelAndMain() {
    const panel = document.querySelector<HTMLElement>(".admin-agent-panel");
    const main = screen.getByTestId("page-content").closest("main");
    if (!panel || !main) throw new Error("panel or main not found");
    return { panel, main };
  }

  it.each([
    ["open", "0", "320px"],
    ["collapsed", "1", "48px"],
  ])("%s: the panel's width and main's right margin both add the inset to %s", async (_state, stored, px) => {
    localStorage.setItem("admin_assistant_collapsed", stored);
    renderLayout("/admin", "my-valid-token");
    await act(async () => {});
    const { panel, main } = panelAndMain();
    const expected = `calc(${px} + env(safe-area-inset-right))`;
    expect(agentWidthCss(stored === "1")).toBe(expected);
    expect(panel.getAttribute("style")).toContain(`width: ${expected}`);
    expect(main.getAttribute("style")).toContain(`margin-right: ${expected}`);
  });
});
