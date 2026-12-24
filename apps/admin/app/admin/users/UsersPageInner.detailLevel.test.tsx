/**
 * Sociable tests for the answer detail level on the admin Users page.
 *
 * Cluster: UsersPageInner -> useClient (real) -> fetch (seam, URL-routed), next/navigation.
 *
 * Behaviour verified: the Advanced settings band has an "Answer detail level" select (Not set,
 * Plain, Balanced, Technical) starting at the user's own value; the effective level and its source
 * (direct, a group, none) are shown; clearing an own level says which group's level would then
 * apply; Save sets or clears it through its own endpoint and leaves it alone when unchanged.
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

function json(data: unknown): Response {
  return new Response(JSON.stringify(data), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

const NO_BOXES = { model: false, tokens: false, cost: false };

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
    detail_level: null,
    group_detail_level: null,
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
    detail_level: null,
    month_tokens: 0,
    month_cost_usd: "0",
    month_cost_partial: false,
    effective_access: effective(),
    ...overrides,
  };
}

function routeFetch(users: unknown[]) {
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
    return Promise.resolve(json({}));
  });
}

function levelCalls() {
  return fetchStub.mock.calls.filter(
    ([u, init]) =>
      String(u).endsWith("/api/admin/users/user-1/detail-level") &&
      (init as RequestInit | undefined)?.method === "PATCH"
  );
}

async function openAdvanced(user: ReturnType<typeof userEvent.setup>) {
  await screen.findByText("Jordan Rivera");
  await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
  await user.click(screen.getByRole("menuitem", { name: "Advanced settings" }));
  return screen.findByLabelText("Answer detail level");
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

describe("Advanced settings band — answer detail level", () => {
  it("offers Not set, Plain, Balanced and Technical, starting at the user's own level", async () => {
    const user = userEvent.setup();
    routeFetch([makeUser({ detail_level: "balanced" })]);
    renderPage();
    const select = await openAdvanced(user);
    expect(select).toHaveValue("balanced");
    expect(
      within(select)
        .getAllByRole("option")
        .map((o) => o.textContent)
    ).toEqual(["Not set", "Plain", "Balanced", "Technical"]);
  });

  it.each([
    [
      "the user's own level",
      { detail_level: { level: "technical", source: direct } },
      "In force: Technical — direct",
    ],
    [
      "a group's level",
      { detail_level: { level: "plain", source: finance } },
      "In force: Plain — via the Finance group",
    ],
    ["no level at all", {}, "In force: Not set"],
  ])("shows the effective level and its source: %s", async (_name, effectiveOverrides, text) => {
    const user = userEvent.setup();
    routeFetch([makeUser({ effective_access: effective(effectiveOverrides) })]);
    renderPage();
    await openAdvanced(user);
    expect(
      document.querySelector('[data-agent-id="user-detail-level-effective-user-1"]')
    ).toHaveTextContent(text);
  });

  it("links the group that gives the level to the Groups page", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        effective_access: effective({ detail_level: { level: "plain", source: finance } }),
      }),
    ]);
    renderPage();
    await openAdvanced(user);
    const line = document.querySelector(
      '[data-agent-id="user-detail-level-effective-user-1"]'
    ) as HTMLElement;
    expect(within(line).getByRole("link", { name: "Finance" })).toHaveAttribute(
      "href",
      "/admin/groups"
    );
  });

  it("clearing an own level says which group's level would then apply", async () => {
    const user = userEvent.setup();
    routeFetch([
      makeUser({
        detail_level: "technical",
        effective_access: effective({
          detail_level: { level: "technical", source: direct },
          group_detail_level: { level: "plain", source: finance },
        }),
      }),
    ]);
    renderPage();
    const select = await openAdvanced(user);
    expect(screen.queryByTestId("still-note")).not.toBeInTheDocument();
    await user.selectOptions(select, "Not set");
    expect(await screen.findByTestId("still-note")).toHaveTextContent(
      "Plain would apply through the Finance group"
    );
  });

  it("Save sets the level through its own endpoint, and clears it with null", async () => {
    const user = userEvent.setup();
    routeFetch([makeUser()]);
    renderPage();
    const select = await openAdvanced(user);
    await user.selectOptions(select, "Plain");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(levelCalls()).toHaveLength(1));
    expect(JSON.parse((levelCalls()[0][1] as RequestInit).body as string)).toEqual({
      detail_level: "plain",
    });
  });

  it("Save sends null when an own level is cleared", async () => {
    const user = userEvent.setup();
    routeFetch([makeUser({ detail_level: "technical" })]);
    renderPage();
    const select = await openAdvanced(user);
    await user.selectOptions(select, "Not set");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(levelCalls()).toHaveLength(1));
    expect(JSON.parse((levelCalls()[0][1] as RequestInit).body as string)).toEqual({
      detail_level: null,
    });
  });

  it("Save sends nothing for a level that did not change", async () => {
    const user = userEvent.setup();
    routeFetch([makeUser({ detail_level: "balanced" })]);
    renderPage();
    await openAdvanced(user);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(screen.queryByLabelText("Answer detail level")).not.toBeInTheDocument()
    );
    expect(levelCalls()).toHaveLength(0);
  });
});
