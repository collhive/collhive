/**
 * Sociable tests for effective access on the admin Users page.
 *
 * Cluster: UsersPageInner -> useClient (real) -> fetch (seam, URL-routed), next/navigation.
 *
 * Behaviour verified: each effective part shows where it comes from (direct, one group, two
 * groups) in the list and in the editors, group names link to the Groups page, turning a direct
 * setting off while a group still grants it says so, and a user in no group looks as before.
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

const direct = { kind: "direct" as const };
const finance = { kind: "group" as const, group_id: "g-fin", group_name: "Finance" };
const support = { kind: "group" as const, group_id: "g-sup", group_name: "Support" };
const itAdmins = { kind: "group" as const, group_id: "g-it", group_name: "IT admins" };
const contractors = { kind: "group" as const, group_id: "g-con", group_name: "Contractors" };

function json(data: unknown): Response {
  return new Response(JSON.stringify(data), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

const NO_BOXES = { model: false, tokens: false, cost: false };
const TOKENS = { ...NO_BOXES, tokens: true };

function effective(overrides: Record<string, unknown> = {}) {
  return {
    personas: [],
    security_profile: null,
    debug: false,
    debug_sources: [],
    usage: NO_BOXES,
    usage_sources: { model: [], tokens: [], cost: [] },
    is_admin: false,
    admin_sources: [],
    group_security_profile: null,
    group_usage: NO_BOXES,
    group_usage_sources: { model: [], tokens: [], cost: [] },
    ...overrides,
  };
}

function makeUser(overrides: Record<string, unknown> = {}) {
  return {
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
    usage: NO_BOXES,
    month_tokens: 0,
    month_cost_usd: "0",
    month_cost_partial: false,
    effective_access: effective(),
    ...overrides,
  };
}

function routeFetch(users: unknown[], connections: unknown[] = []) {
  fetchStub.mockImplementation((url: string) => {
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
      return Promise.resolve(json({ items: users, total: users.length }));
    }
    if (/\/api\/admin\/users\/[^/]+\/personas$/.test(url))
      return Promise.resolve(json(connections));
    return Promise.resolve(json([]));
  });
}

async function openMenuItem(user: ReturnType<typeof userEvent.setup>, item: string) {
  await screen.findByText("Jordan Rivera");
  await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
  await user.click(screen.getByRole("menuitem", { name: item }));
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <UsersPageInner />
    </AuthProvider>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  localStorage.clear();
  sessionStorage.clear();
});

describe("Users list — effective access from groups", () => {
  it("marks admin, DEBUG and the profile a group grants, naming the group on hover", async () => {
    routeFetch([
      makeUser({
        effective_access: effective({
          is_admin: true,
          admin_sources: [itAdmins],
          debug: true,
          debug_sources: [finance],
          security_profile: { profile_id: "sp-1", name: "Contractors", source: contractors },
        }),
      }),
    ]);
    renderPage();
    await screen.findByText("Jordan Rivera");
    const row = document.querySelector('[data-agent-id="user-1"]') as HTMLElement;
    expect(within(row).getByText("Admin via group").closest("span[title]")).toHaveAttribute(
      "title",
      "Via IT admins"
    );
    expect(within(row).getByText("Debug via group")).toBeInTheDocument();
    // The group names are in the text too, not only in the hover title.
    expect(within(row).getByText("(IT admins)")).toBeInTheDocument();
    expect(within(row).getByText("(Finance)")).toBeInTheDocument();
    const profile = document.querySelector('[data-agent-id="user-profile-user-1"]') as HTMLElement;
    expect(within(profile).getByText("Contractors")).toBeInTheDocument();
    expect(within(profile).getByText("via group")).toBeInTheDocument();
    expect(within(profile).queryByText("None")).not.toBeInTheDocument();
  });

  it("a user in no group looks as before", async () => {
    routeFetch([makeUser({ debug_enabled: true, role: "admin" })]);
    renderPage();
    await screen.findByText("Jordan Rivera");
    const row = document.querySelector('[data-agent-id="user-1"]') as HTMLElement;
    expect(within(row).queryByText(/via group/)).not.toBeInTheDocument();
    expect(within(row).getByText("Debug")).toBeInTheDocument();
    expect(within(row).getByText("None")).toBeInTheDocument();
  });
});

describe("Advanced settings band — sources and the still-on note", () => {
  it("shows DEBUG and Show usage sources: direct plus one group, and two groups", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        debug_enabled: true,
        effective_access: effective({
          debug: true,
          debug_sources: [direct, finance],
          usage: TOKENS,
          usage_sources: { model: [], tokens: [finance, support], cost: [] },
        }),
      }),
    ]);
    renderPage();
    await openMenuItem(user, "Advanced settings");

    const debugLine = document.querySelector('[data-agent-id="user-debug-effective-user-1"]');
    expect(debugLine).toHaveTextContent("DEBUG is on — direct, via the Finance group");
    const usageLine = document.querySelector(
      '[data-agent-id="user-usage-effective-tokens-user-1"]'
    );
    expect(usageLine).toHaveTextContent(
      "Show usage: Tokens is on — via the Finance group and the Support group"
    );
    // Group names link to the Groups page (it has no per-group deep link).
    for (const link of within(usageLine as HTMLElement).getAllByRole("link")) {
      expect(link).toHaveAttribute("href", "/admin/groups");
    }
    expect(
      within(usageLine as HTMLElement)
        .getAllByRole("link")
        .map((l) => l.textContent)
    ).toEqual(["Finance", "Support"]);
  });

  it("says a direct DEBUG-off will not switch it off while a group grants it", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        debug_enabled: true,
        effective_access: effective({ debug: true, debug_sources: [direct, finance] }),
      }),
    ]);
    renderPage();
    await openMenuItem(user, "Advanced settings");
    expect(screen.queryByTestId("still-note")).not.toBeInTheDocument();

    await user.click(screen.getByLabelText("Show debug"));
    const note = await screen.findByTestId("still-note");
    expect(note).toHaveTextContent("Still on through the Finance group");
    expect(within(note).getByRole("link", { name: "Finance" })).toHaveAttribute(
      "href",
      "/admin/groups"
    );
  });

  it("a user in no group shows no sources and no note", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        debug_enabled: true,
        effective_access: effective({ debug: true, debug_sources: [direct] }),
      }),
    ]);
    renderPage();
    await openMenuItem(user, "Advanced settings");
    await user.click(screen.getByLabelText("Show debug"));
    expect(screen.queryByTestId("access-sources")).not.toBeInTheDocument();
    expect(screen.queryByTestId("still-note")).not.toBeInTheDocument();
  });
});

describe("Lowering a direct setting — what the groups alone leave", () => {
  const box = (name: "Model" | "Tokens" | "Cost") =>
    within(screen.getByRole("group", { name: "Show usage" })).getByRole("checkbox", { name });

  it("Show usage: per box - a direct Tokens box over a group's; turning it off says it stays on", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        usage: { model: false, tokens: true, cost: true },
        effective_access: effective({
          usage: { model: false, tokens: true, cost: true },
          usage_sources: { model: [], tokens: [direct, finance], cost: [direct] },
          group_usage: TOKENS,
          group_usage_sources: { model: [], tokens: [finance], cost: [] },
        }),
      }),
    ]);
    renderPage();
    await openMenuItem(user, "Advanced settings");
    expect(screen.queryByTestId("still-note")).not.toBeInTheDocument();

    // Cost is only direct: turning it off leaves nothing to warn about.
    await user.click(box("Cost"));
    expect(screen.queryByTestId("still-note")).not.toBeInTheDocument();

    // Tokens is also given by the group: it stays on through it.
    await user.click(box("Tokens"));
    const note = await screen.findByTestId("still-note");
    expect(note).toHaveTextContent("Still on through the Finance group");
    expect(within(note).getByRole("link", { name: "Finance" })).toHaveAttribute(
      "href",
      "/admin/groups"
    );

    // Back on: nothing to warn about.
    await user.click(box("Tokens"));
    expect(screen.queryByTestId("still-note")).not.toBeInTheDocument();
  });

  it("Show usage: no note when no group gives any", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        usage: TOKENS,
        effective_access: effective({
          usage: TOKENS,
          usage_sources: { model: [], tokens: [direct], cost: [] },
        }),
      }),
    ]);
    renderPage();
    await openMenuItem(user, "Advanced settings");
    await user.click(box("Tokens"));
    expect(screen.queryByTestId("still-note")).not.toBeInTheDocument();
  });

  it("profile: the clear choice says which group profile would then apply", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        security_profile_id: "sp-direct",
        security_profile_name: "Direct",
        effective_access: effective({
          security_profile: {
            profile_id: "sp-direct",
            name: "Direct",
            source: direct,
          },
          group_security_profile: { profile_id: "sp-1", name: "Contractors", source: contractors },
        }),
      }),
    ]);
    renderPage();
    await openMenuItem(user, "Security profile");
    expect(
      screen.getByRole("option", {
        name: "Clear — the Contractors profile from the Contractors group will apply",
      })
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "No profile (not narrowed)" })
    ).not.toBeInTheDocument();
  });

  it("profile: with no direct profile the current choice is plain 'No profile'", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        effective_access: effective({
          security_profile: { profile_id: "sp-1", name: "Contractors", source: contractors },
          group_security_profile: { profile_id: "sp-1", name: "Contractors", source: contractors },
        }),
      }),
    ]);
    renderPage();
    await openMenuItem(user, "Security profile");
    expect(screen.getByRole("option", { name: "No profile" })).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: /^Clear/ })).not.toBeInTheDocument();
  });

  it("profile: with no group profile the clear choice reads as before", async () => {
    const user = userEvent.setup();
    routeFetch([makeUser({ security_profile_id: "sp-direct", security_profile_name: "Direct" })]);
    renderPage();
    await openMenuItem(user, "Security profile");
    expect(screen.getByRole("option", { name: "No profile (not narrowed)" })).toBeInTheDocument();
  });
});

describe("Role, profile and personas — sources", () => {
  it("role band: admin through a group, and the still-an-admin note on a direct demotion", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        role: "admin",
        effective_access: effective({ is_admin: true, admin_sources: [direct, itAdmins] }),
      }),
    ]);
    renderPage();
    await openMenuItem(user, "Change role");
    expect(
      document.querySelector('[data-agent-id="user-admin-effective-user-1"]')
    ).toHaveTextContent("Admin — direct, via the IT admins group");
    await user.selectOptions(screen.getByLabelText("Change role"), "user");
    expect(await screen.findByTestId("still-note")).toHaveTextContent(
      "Still an admin through the IT admins group"
    );
  });

  it("profile band: the profile in force and its group", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        effective_access: effective({
          security_profile: { profile_id: "sp-1", name: "Contractors", source: contractors },
        }),
      }),
    ]);
    renderPage();
    await openMenuItem(user, "Security profile");
    expect(
      document.querySelector('[data-agent-id="user-profile-effective-user-1"]')
    ).toHaveTextContent("In force: Contractors — via the Contractors group");
  });

  it("personas panel: every persona reached, each with its sources", async () => {
    const user = userEvent.setup();
    routeFetch(
      [
        makeUser({
          effective_access: effective({
            personas: [
              { persona_id: "p-1", name: "Support desk", enabled: true, sources: [direct] },
              { persona_id: "p-2", name: "Finance", enabled: true, sources: [finance] },
              {
                persona_id: "p-3",
                name: "Legal",
                enabled: true,
                sources: [finance, support],
              },
            ],
          }),
        }),
      ],
      [
        {
          persona_id: "p-1",
          name: "Support desk",
          enabled: true,
          connected_at: "2026-09-01T00:00:00Z",
        },
      ]
    );
    renderPage();
    await openMenuItem(user, "Personas");
    const list = await screen.findByRole("list", { name: "Effective personas of Jordan Rivera" });
    const items = within(list).getAllByRole("listitem");
    expect(items[0]).toHaveTextContent("Support desk — direct");
    expect(items[1]).toHaveTextContent("Finance — via the Finance group");
    expect(items[2]).toHaveTextContent("Legal — via the Finance group and the Support group");
    await waitFor(() => expect(screen.getAllByRole("link")).toHaveLength(3));
  });

  it("personas panel: a user with only direct personas shows no effective list", async () => {
    const user = userEvent.setup();
    routeFetch(
      [
        makeUser({
          effective_access: effective({
            personas: [
              { persona_id: "p-1", name: "Support desk", enabled: true, sources: [direct] },
            ],
          }),
        }),
      ],
      [
        {
          persona_id: "p-1",
          name: "Support desk",
          enabled: true,
          connected_at: "2026-09-01T00:00:00Z",
        },
      ]
    );
    renderPage();
    await openMenuItem(user, "Personas");
    await screen.findByRole("list", { name: "Personas connected to Jordan Rivera" });
    expect(screen.queryByRole("list", { name: /Effective personas/ })).not.toBeInTheDocument();
  });
});
