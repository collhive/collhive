/**
 * Sociable tests for GroupsPageInner — the admin Groups page.
 *
 * Cluster: GroupsPageInner → panels/modal → useClient (real) → fetch (seam,
 * URL+method-routed). next/navigation mocked.
 *
 * Behaviour verified:
 *   1. The list shows groups in the server's precedence order with counts and
 *      badges, and the one-line explanation of precedence.
 *   2. Move up / down PUTs the whole id list to /precedence.
 *   3. Create POSTs a display name; a 409 name clash shows under the field.
 *   4. Delete shows the preview in plain words; a preview that would leave no
 *      admin refuses and offers no Delete.
 *   5. Members: add through the candidate search, remove several at once, and
 *      the last-admin guard's 409 is shown.
 *   6. Settings call their own endpoints; a refused unmark shows the 409.
 */

import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AGENT_NAVIGATE_EVENT } from "@/lib/agentEvents";
import { AuthProvider } from "@/lib/auth";
import { GroupsPageInner } from "./GroupsPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const searchParamsGet = vi.hoisted(() => vi.fn((_name: string) => null as string | null));
const searchParams = vi.hoisted(() => ({ get: searchParamsGet }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => "/admin/groups",
  useSearchParams: () => searchParams,
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const BASE = {
  security_profile_id: null,
  security_profile_name: null,
  profile_precedence: 1,
  debug_enabled: false,
  usage: { model: false, tokens: false, cost: false },
  detail_level: null,
  members_are_admins: false,
  created_at: "2026-11-01T00:00:00Z",
  updated_at: "2026-11-01T00:00:00Z",
};

const FINANCE = {
  ...BASE,
  id: "g-fin",
  name: "Finance",
  member_count: 12,
  persona_count: 2,
  security_profile_id: "prof-1",
  security_profile_name: "Contractors",
  debug_enabled: true,
  usage: { model: false, tokens: true, cost: false },
  detail_level: "balanced",
  members_are_admins: true,
};
const SUPPORT = { ...BASE, id: "g-sup", name: "Support", member_count: 1, persona_count: 0 };
const OPS = { ...BASE, id: "g-ops", name: "Ops", member_count: 0, persona_count: 1 };

const DETAIL = {
  ...FINANCE,
  members: [
    {
      user_id: "u-ann",
      email: "ann@example.com",
      display_name: "Ann",
      role: "admin",
      active: true,
      added_at: "2026-11-01T00:00:00Z",
    },
    {
      user_id: "u-bob",
      email: "bob@example.com",
      display_name: "Bob",
      role: "user",
      active: false,
      added_at: "2026-11-01T00:00:00Z",
    },
    {
      user_id: "u-cy",
      email: "cy@example.com",
      display_name: "Cy",
      role: "user",
      active: true,
      added_at: "2026-11-01T00:00:00Z",
    },
  ],
  personas: [{ persona_id: "p-fin", name: "Finance", enabled: true, icon_url: null }],
};

const PREVIEW = {
  group_id: "g-fin",
  name: "Finance",
  member_count: 12,
  inactive_member_count: 3,
  personas_lost: [{ persona_id: "p-fin", name: "Finance", members_losing: 4 }],
  profile_changed_members: 0,
  profile_removed_members: 0,
  debug_lost_members: 0,
  usage_visibility_reduced_members: 0,
  admin_lost_members: 2,
  detail_level_changed_members: 0,
  would_leave_no_admin: false,
  would_remove_own_admin: false,
};

const PERSONAS = [
  { id: "p-fin", name: "Finance", enabled: true, description: null },
  { id: "p-hr", name: "HR", enabled: true, description: null },
];
const PROFILES = [{ id: "prof-1", name: "Contractors" }];
const CANDIDATES = [
  { user_id: "u-dan", email: "dan@example.com", display_name: "Dan", role: "user", active: true },
  { user_id: "u-eve", email: "eve@example.com", display_name: "Eve", role: "user", active: false },
];

/** Per-test overrides: `METHOD suffix` -> a Response factory. */
const overrides = new Map<string, () => Response>();

function route(groups = [FINANCE, SUPPORT, OPS]) {
  overrides.clear();
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    const u = String(url).replace("http://localhost:8000", "");
    const path = u.split("?")[0];
    for (const [key, make] of overrides) {
      const [m, suffix] = key.split(" ");
      if (m === method && path.endsWith(suffix)) return Promise.resolve(make());
    }
    if (path === "/api/admin/groups" && method === "GET")
      return Promise.resolve(jsonResponse(groups));
    if (path === "/api/admin/groups" && method === "POST") {
      return Promise.resolve(jsonResponse({ ...DETAIL, id: "g-new", name: "New one" }, 201));
    }
    if (path === "/api/admin/groups/precedence" && method === "PUT") {
      const ids = JSON.parse(init?.body as string).group_ids as string[];
      return Promise.resolve(jsonResponse(ids.map((id) => groups.find((g) => g.id === id))));
    }
    if (path === "/api/admin/groups/g-fin" && method === "GET") {
      return Promise.resolve(jsonResponse(DETAIL));
    }
    if (path === "/api/admin/groups/g-fin/delete-preview") {
      return Promise.resolve(jsonResponse(PREVIEW));
    }
    if (path === "/api/admin/groups/g-fin" && method === "DELETE") {
      return Promise.resolve(jsonResponse(PREVIEW));
    }
    if (path === "/api/admin/groups/g-fin/member-candidates") {
      return Promise.resolve(jsonResponse(CANDIDATES));
    }
    if (/\/g-fin\/(members|personas)/.test(path)) {
      return Promise.resolve(jsonResponse({ group: DETAIL, changed: [] }));
    }
    if (path.startsWith("/api/admin/groups/g-fin")) return Promise.resolve(jsonResponse(DETAIL));
    if (path === "/api/admin/personas") return Promise.resolve(jsonResponse(PERSONAS));
    if (path === "/api/admin/security-profiles") return Promise.resolve(jsonResponse(PROFILES));
    return Promise.resolve(jsonResponse({}));
  });
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <AuthProvider>
      <GroupsPageInner />
    </AuthProvider>
  );
}

function callsTo(suffix: string, method: string) {
  return fetchStub.mock.calls.filter(
    ([u, init]) =>
      String(u).split("?")[0].endsWith(suffix) &&
      ((init as RequestInit | undefined)?.method ?? "GET").toUpperCase() === method
  );
}

function bodyOf(call: unknown[]) {
  return JSON.parse((call[1] as RequestInit).body as string);
}

function groupRowNames(): string[] {
  const table = screen.getByRole("table", { name: "Groups" });
  return within(table)
    .getAllByRole("row")
    .slice(1)
    .map((r) => within(r).getAllByRole("cell")[1]?.textContent ?? "");
}

async function openMenu(user: ReturnType<typeof userEvent.setup>, group: string, item: string) {
  await user.click(await screen.findByRole("button", { name: `Actions for ${group}` }));
  await user.click(await screen.findByRole("menuitem", { name: item }));
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  searchParamsGet.mockReset();
  searchParamsGet.mockReturnValue(null);
  localStorage.clear();
});

describe("GroupsPageInner — ?group= link", () => {
  it("opens that group's editor once the list has loaded", async () => {
    searchParamsGet.mockImplementation((name: string) => (name === "group" ? "g-fin" : null));
    route();
    renderPage();
    const panel = await screen.findByRole("region", { name: "Edit Finance" });
    await within(panel).findByRole("list", { name: "Members of Finance" });
    expect(screen.queryByRole("region", { name: "Edit Support" })).not.toBeInTheDocument();
  });

  it("scrolls the group's row into view once the editor is open", async () => {
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    searchParamsGet.mockImplementation((name: string) => (name === "group" ? "g-fin" : null));
    route();
    renderPage();
    await screen.findByRole("region", { name: "Edit Finance" });
    await waitFor(() => expect(scroll).toHaveBeenCalled());
  });

  it("an assistant navigation refetches the open group and shows what changed", async () => {
    searchParamsGet.mockImplementation((name: string) => (name === "group" ? "g-fin" : null));
    route();
    renderPage();
    const panel = await screen.findByRole("region", { name: "Edit Finance" });
    await within(panel).findByRole("list", { name: "Members of Finance" });
    expect(callsTo("/api/admin/groups/g-fin", "GET")).toHaveLength(1);

    overrides.set("GET /api/admin/groups/g-fin", () =>
      jsonResponse({ ...DETAIL, name: "Finance (renamed)" })
    );
    act(() => {
      window.dispatchEvent(
        new CustomEvent(AGENT_NAVIGATE_EVENT, { detail: { route: "/admin/groups?group=g-fin" } })
      );
    });
    expect(
      await screen.findByRole("region", { name: "Edit Finance (renamed)" })
    ).toBeInTheDocument();
    expect(callsTo("/api/admin/groups/g-fin", "GET")).toHaveLength(2);
  });

  it("opens nothing for a group that does not exist", async () => {
    searchParamsGet.mockImplementation((name: string) => (name === "group" ? "g-nope" : null));
    route();
    renderPage();
    await screen.findByText("12 members");
    expect(screen.queryByRole("region", { name: /^Edit / })).not.toBeInTheDocument();
  });
});

describe("GroupsPageInner — list and order", () => {
  it("lists groups in precedence order with counts and badges, and explains precedence", async () => {
    route();
    renderPage();
    expect(await screen.findByText("12 members")).toBeInTheDocument();
    expect(groupRowNames()).toEqual(["Finance", "Support", "Ops"]);
    expect(screen.getByText("1 member")).toBeInTheDocument();
    expect(screen.getByText("2 personas")).toBeInTheDocument();
    expect(screen.getByText("Profile: Contractors")).toBeInTheDocument();
    expect(screen.getByText("DEBUG")).toBeInTheDocument();
    expect(screen.getByText("Show usage: tokens")).toBeInTheDocument();
    expect(screen.getByText("Detail: Balanced")).toBeInTheDocument();
    expect(screen.getByText("Members are admins")).toBeInTheDocument();
    expect(screen.getAllByText("No settings")).toHaveLength(2);
    expect(screen.getByText(/The order is the precedence/)).toBeInTheDocument();
  });

  it("shows an empty state", async () => {
    route([]);
    renderPage();
    expect(await screen.findByText(/No groups yet/)).toBeInTheDocument();
  });

  it("Move down PUTs the whole id list in the new order; the first Up and the last Down are disabled", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    expect(screen.getByRole("button", { name: "Move Finance up" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Move Ops down" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Move Finance down" }));
    await waitFor(() => expect(callsTo("/api/admin/groups/precedence", "PUT")).toHaveLength(1));
    expect(bodyOf(callsTo("/api/admin/groups/precedence", "PUT")[0])).toEqual({
      group_ids: ["g-sup", "g-fin", "g-ops"],
    });
    await waitFor(() => expect(groupRowNames()).toEqual(["Support", "Finance", "Ops"]));
    // Focus stays on the button that was used.
    expect(screen.getByRole("button", { name: "Move Finance down" })).toHaveFocus();
  });

  it("a refused order shows the message and reloads", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    overrides.set("PUT /api/admin/groups/precedence", () =>
      jsonResponse({ detail: "The order changed. Reload and try again." }, 422)
    );
    await user.click(screen.getByRole("button", { name: "Move Ops up" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The order changed");
    await waitFor(() => expect(groupRowNames()).toEqual(["Finance", "Support", "Ops"]));
  });
});

describe("GroupsPageInner — create", () => {
  it("POSTs the display name only and opens the new group's editor", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    await user.click(screen.getByRole("button", { name: "New group" }));
    await user.type(screen.getByLabelText("Name"), "  Legal ");
    await user.click(screen.getByRole("button", { name: "Create group" }));
    await waitFor(() => expect(callsTo("/api/admin/groups", "POST")).toHaveLength(1));
    expect(bodyOf(callsTo("/api/admin/groups", "POST")[0])).toEqual({ name: "Legal" });
  });

  it("shows a 409 name clash under the field and keeps the panel open", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    overrides.set("POST /api/admin/groups", () =>
      jsonResponse({ detail: "A group named Finance already exists." }, 409)
    );
    await user.click(screen.getByRole("button", { name: "New group" }));
    await user.type(screen.getByLabelText("Name"), "finance");
    await user.click(screen.getByRole("button", { name: "Create group" }));
    expect(await screen.findByText("A group named Finance already exists.")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "New group" })).toBeInTheDocument();
  });
});

describe("GroupsPageInner — delete", () => {
  it("shows what the members lose, in plain words, then DELETEs", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    await openMenu(user, "Finance", "Delete");
    const dialog = await screen.findByRole("dialog");
    const list = await within(dialog).findByRole("list", {
      name: "What deleting this group changes",
    });
    expect(within(list).getByText("12 members, 3 inactive.")).toBeInTheDocument();
    expect(within(list).getByText("4 lose the Finance persona.")).toBeInTheDocument();
    expect(within(list).getByText("2 lose admin.")).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(callsTo("/api/admin/groups/g-fin", "DELETE")).toHaveLength(1));
  });

  it("refuses, with the reason and no Delete, when it would leave no admin", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    overrides.set("GET /api/admin/groups/g-fin/delete-preview", () =>
      jsonResponse({ ...PREVIEW, would_leave_no_admin: true })
    );
    await openMenu(user, "Finance", "Delete");
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/would leave none/)).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Delete" })).not.toBeInTheDocument();
    expect(callsTo("/api/admin/groups/g-fin", "DELETE")).toHaveLength(0);
  });
});

describe("GroupsPageInner — editor", () => {
  async function openEditor() {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    await openMenu(user, "Finance", "Edit");
    const panel = await screen.findByRole("region", { name: "Edit Finance" });
    await within(panel).findByRole("list", { name: "Members of Finance" });
    return { user, panel };
  }

  it("lists the members with an Inactive flag, and the candidates with theirs", async () => {
    const { panel } = await openEditor();
    const members = within(panel).getByRole("list", { name: "Members of Finance" });
    expect(within(members).getByText("Ann")).toBeInTheDocument();
    expect(within(members).getByText("Inactive")).toBeInTheDocument();
    const candidates = await within(panel).findByRole("list", { name: "Users who can be added" });
    expect(within(candidates).getByText("Dan")).toBeInTheDocument();
    expect(within(candidates).getByText("Inactive")).toBeInTheDocument();
  });

  it("adds a candidate and removes several members in one call", async () => {
    const { user, panel } = await openEditor();
    await user.click(await within(panel).findByRole("button", { name: "Add Dan" }));
    await waitFor(() => expect(callsTo("/api/admin/groups/g-fin/members", "POST")).toHaveLength(1));
    expect(bodyOf(callsTo("/api/admin/groups/g-fin/members", "POST")[0])).toEqual({
      user_ids: ["u-dan"],
    });

    await user.click(within(panel).getByLabelText("Select Ann"));
    await user.click(within(panel).getByLabelText("Select Bob"));
    await user.click(within(panel).getByRole("button", { name: "Remove selected (2)" }));
    await waitFor(() =>
      expect(callsTo("/api/admin/groups/g-fin/members/remove", "POST")).toHaveLength(1)
    );
    expect(bodyOf(callsTo("/api/admin/groups/g-fin/members/remove", "POST")[0])).toEqual({
      user_ids: ["u-ann", "u-bob"],
    });
  });

  it("shows the last-admin guard's 409 and keeps the ticked members", async () => {
    const { user, panel } = await openEditor();
    overrides.set("POST /api/admin/groups/g-fin/members/remove", () =>
      jsonResponse({ detail: "That would leave no admin able to sign in." }, 409)
    );
    await user.click(within(panel).getByLabelText("Select Ann"));
    await user.click(within(panel).getByRole("button", { name: "Remove selected (1)" }));
    expect(
      await within(panel).findByText("That would leave no admin able to sign in.")
    ).toBeInTheDocument();
    expect(within(panel).getByLabelText("Select Ann")).toBeChecked();
  });

  it("attaches and detaches a persona", async () => {
    const { user, panel } = await openEditor();
    await user.click(await within(panel).findByPlaceholderText("Search personas…"));
    await user.click(await screen.findByText("HR"));
    await user.click(within(panel).getByRole("button", { name: "Attach" }));
    await waitFor(() =>
      expect(callsTo("/api/admin/groups/g-fin/personas", "POST")).toHaveLength(1)
    );
    expect(bodyOf(callsTo("/api/admin/groups/g-fin/personas", "POST")[0])).toEqual({
      persona_ids: ["p-hr"],
    });
    await user.click(within(panel).getByRole("button", { name: "Detach Finance" }));
    await waitFor(() =>
      expect(callsTo("/api/admin/groups/g-fin/personas/p-fin", "DELETE")).toHaveLength(1)
    );
  });

  it("each setting calls its own endpoint", async () => {
    const { user, panel } = await openEditor();
    await user.click(within(panel).getByLabelText("Show debug"));
    await waitFor(() => expect(callsTo("/api/admin/groups/g-fin/debug", "PATCH")).toHaveLength(1));
    expect(bodyOf(callsTo("/api/admin/groups/g-fin/debug", "PATCH")[0])).toEqual({
      debug_enabled: false,
    });

    const usageBoxes = within(within(panel).getByRole("group", { name: "Show usage" }));
    expect(usageBoxes.getByRole("checkbox", { name: "Model" })).not.toBeChecked();
    expect(usageBoxes.getByRole("checkbox", { name: "Tokens" })).toBeChecked();
    expect(usageBoxes.getByRole("checkbox", { name: "Cost" })).not.toBeChecked();
    await user.click(usageBoxes.getByRole("checkbox", { name: "Cost" }));
    await waitFor(() =>
      expect(callsTo("/api/admin/groups/g-fin/usage-visibility", "PATCH")).toHaveLength(1)
    );
    expect(bodyOf(callsTo("/api/admin/groups/g-fin/usage-visibility", "PATCH")[0])).toEqual({
      model: false,
      tokens: true,
      cost: true,
    });

    await user.selectOptions(within(panel).getByLabelText("Security profile"), "");
    await waitFor(() =>
      expect(callsTo("/api/admin/groups/g-fin/security-profile", "PUT")).toHaveLength(1)
    );
    expect(bodyOf(callsTo("/api/admin/groups/g-fin/security-profile", "PUT")[0])).toEqual({
      security_profile_id: null,
    });
  });

  it("the answer detail level shows the group's value and sets or clears it through its endpoint", async () => {
    const { user, panel } = await openEditor();
    const select = within(panel).getByLabelText("Answer detail level");
    expect(select).toHaveValue("balanced");
    expect(
      within(select)
        .getAllByRole("option")
        .map((o) => o.textContent)
    ).toEqual(["Not set", "Plain", "Balanced", "Technical"]);

    await user.selectOptions(select, "Technical");
    await waitFor(() =>
      expect(callsTo("/api/admin/groups/g-fin/detail-level", "PATCH")).toHaveLength(1)
    );
    expect(bodyOf(callsTo("/api/admin/groups/g-fin/detail-level", "PATCH")[0])).toEqual({
      detail_level: "technical",
    });

    await user.selectOptions(select, "Not set");
    await waitFor(() =>
      expect(callsTo("/api/admin/groups/g-fin/detail-level", "PATCH")).toHaveLength(2)
    );
    expect(bodyOf(callsTo("/api/admin/groups/g-fin/detail-level", "PATCH")[1])).toEqual({
      detail_level: null,
    });
  });

  it("a refused detail-level change shows its message", async () => {
    const { user, panel } = await openEditor();
    overrides.set("PATCH /api/admin/groups/g-fin/detail-level", () =>
      jsonResponse({ detail: "Not a level." }, 422)
    );
    await user.selectOptions(within(panel).getByLabelText("Answer detail level"), "Plain");
    expect(await within(panel).findByText("Not a level.")).toBeInTheDocument();
  });

  it("unmarking admin that would leave no admin shows the 409 message", async () => {
    const { user, panel } = await openEditor();
    overrides.set("PATCH /api/admin/groups/g-fin/admin-flag", () =>
      jsonResponse({ detail: "That would leave no admin able to sign in." }, 409)
    );
    await user.click(within(panel).getByLabelText("Members are admins"));
    expect(
      await within(panel).findByText("That would leave no admin able to sign in.")
    ).toBeInTheDocument();
    await act(async () => {});
    expect(bodyOf(callsTo("/api/admin/groups/g-fin/admin-flag", "PATCH")[0])).toEqual({
      members_are_admins: false,
    });
  });

  it("renames the group", async () => {
    const { user, panel } = await openEditor();
    const input = within(panel).getByLabelText("Name");
    await user.clear(input);
    await user.type(input, "Inventory");
    await user.click(within(panel).getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(callsTo("/api/admin/groups/g-fin", "PATCH")).toHaveLength(1));
    expect(bodyOf(callsTo("/api/admin/groups/g-fin", "PATCH")[0])).toEqual({ name: "Inventory" });
  });
});

describe("GroupsPageInner — delete preview detail level line", () => {
  it.each([
    [1, "1 gets a different answer detail level."],
    [3, "3 get a different answer detail level."],
  ])("says how many members' level would change (%s)", async (count, line) => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    overrides.set("GET /api/admin/groups/g-fin/delete-preview", () =>
      jsonResponse({ ...PREVIEW, detail_level_changed_members: count })
    );
    await openMenu(user, "Finance", "Delete");
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(line)).toBeInTheDocument();
  });

  it("lists no detail-level line when nobody's level would change", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    await openMenu(user, "Finance", "Delete");
    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("12 members, 3 inactive.");
    expect(within(dialog).queryByText(/answer detail level/)).not.toBeInTheDocument();
  });
});

describe("GroupsPageInner — delete preview profile lines", () => {
  async function previewLines(preview: Record<string, unknown>): Promise<string[]> {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    overrides.set("GET /api/admin/groups/g-fin/delete-preview", () =>
      jsonResponse({ ...PREVIEW, ...preview })
    );
    await openMenu(user, "Finance", "Delete");
    const dialog = await screen.findByRole("dialog");
    const list = await within(dialog).findByRole("list", {
      name: "What deleting this group changes",
    });
    return within(list)
      .getAllByRole("listitem")
      .map((li) => li.textContent ?? "");
  }

  it("counts a member left with no profile once, and the others as a different profile", async () => {
    // The API's changed count INCLUDES the removed ones: 3 changed, 2 of them lose it entirely.
    const lines = await previewLines({ profile_changed_members: 3, profile_removed_members: 2 });
    expect(lines).toContain("2 are left with no security profile (not narrowed).");
    expect(lines).toContain("1 gets a different security profile.");
    expect(lines.filter((l) => /security profile/.test(l))).toHaveLength(2);
  });

  it("says nothing about a different profile when every changed member lost theirs", async () => {
    const lines = await previewLines({ profile_changed_members: 2, profile_removed_members: 2 });
    expect(lines).toContain("2 are left with no security profile (not narrowed).");
    expect(lines.some((l) => /different security profile/.test(l))).toBe(false);
  });

  it("says a different profile alone when nobody loses theirs", async () => {
    const lines = await previewLines({ profile_changed_members: 3, profile_removed_members: 0 });
    expect(lines).toContain("3 get a different security profile.");
    expect(lines.some((l) => /no security profile/.test(l))).toBe(false);
  });
});

describe("GroupsPageInner — search hides the order buttons", () => {
  it("shows Move up/down only on the full list", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    expect(screen.getByRole("button", { name: "Move Finance down" })).toBeInTheDocument();
    await user.type(screen.getByLabelText("Search groups"), "fin");
    expect(screen.queryByRole("button", { name: /^Move Finance/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("columnheader", { name: "Order" })).not.toBeInTheDocument();
    await user.clear(screen.getByLabelText("Search groups"));
    expect(screen.getByRole("button", { name: "Move Finance down" })).toBeInTheDocument();
  });
});

describe("GroupsPageInner — reorders are sent one at a time", () => {
  it("holds the second move until the first answers, then sends the latest order", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    const base = fetchStub.getMockImplementation() as (
      u: string,
      i?: RequestInit
    ) => Promise<Response>;
    const gates: Array<(r: Response) => void> = [];
    fetchStub.mockImplementation((u: string, i?: RequestInit) => {
      if (String(u).endsWith("/api/admin/groups/precedence") && i?.method === "PUT") {
        return new Promise<Response>((resolve) => gates.push(resolve));
      }
      return base(u, i);
    });
    renderPage();
    await screen.findByText("12 members");

    await user.click(screen.getByRole("button", { name: "Move Finance down" }));
    await user.click(screen.getByRole("button", { name: "Move Finance down" }));
    // The page shows the newest order at once, but only one request is in flight.
    expect(groupRowNames()).toEqual(["Support", "Ops", "Finance"]);
    expect(callsTo("/api/admin/groups/precedence", "PUT")).toHaveLength(1);
    expect(bodyOf(callsTo("/api/admin/groups/precedence", "PUT")[0])).toEqual({
      group_ids: ["g-sup", "g-fin", "g-ops"],
    });

    // The first answer is the stale order: it must not replace what is on screen.
    await act(async () => {
      gates[0](jsonResponse([SUPPORT, FINANCE, OPS]));
    });
    await waitFor(() => expect(callsTo("/api/admin/groups/precedence", "PUT")).toHaveLength(2));
    expect(bodyOf(callsTo("/api/admin/groups/precedence", "PUT")[1])).toEqual({
      group_ids: ["g-sup", "g-ops", "g-fin"],
    });
    expect(groupRowNames()).toEqual(["Support", "Ops", "Finance"]);
    await act(async () => {
      gates[1](jsonResponse([SUPPORT, OPS, FINANCE]));
    });
    expect(groupRowNames()).toEqual(["Support", "Ops", "Finance"]);
    expect(callsTo("/api/admin/groups/precedence", "PUT")).toHaveLength(2);
  });
});

describe("GroupsPageInner — load failures are not read as empty", () => {
  it("a failed list shows an error with Retry, not 'No groups yet'", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    overrides.set("GET /api/admin/groups", () => jsonResponse({ detail: "boom" }, 500));
    renderPage();
    expect(await screen.findByRole("alert")).toHaveTextContent("boom");
    expect(screen.queryByText(/No groups yet/)).not.toBeInTheDocument();
    overrides.clear();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText("12 members")).toBeInTheDocument();
  });

  it("a failed candidate search is not 'Everyone is already a member'", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    overrides.set("GET /api/admin/groups/g-fin/member-candidates", () =>
      jsonResponse({ detail: "boom" }, 500)
    );
    renderPage();
    await screen.findByText("12 members");
    await openMenu(user, "Finance", "Edit");
    const panel = await screen.findByRole("region", { name: "Edit Finance" });
    expect(
      await within(panel).findByText("Couldn't load the users who can be added.")
    ).toBeInTheDocument();
    expect(within(panel).queryByText("Everyone is already a member.")).not.toBeInTheDocument();
  });

  it("a failed profiles list disables the select and never shows 'No profile' for a group that has one", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    overrides.set("GET /api/admin/security-profiles", () => jsonResponse({ detail: "boom" }, 500));
    renderPage();
    await screen.findByText("12 members");
    await openMenu(user, "Finance", "Edit");
    const panel = await screen.findByRole("region", { name: "Edit Finance" });
    const select = (await within(panel).findByLabelText("Security profile")) as HTMLSelectElement;
    await waitFor(() => expect(select).toBeDisabled());
    expect(within(panel).getByText("Couldn't load the security profiles.")).toBeInTheDocument();
    expect(select.selectedOptions[0]).toHaveTextContent("Contractors");
  });
});

describe("GroupsPageInner — later moves and the delete refusal", () => {
  it("a move after the first one has answered is sent too", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    await user.click(screen.getByRole("button", { name: "Move Finance down" }));
    await waitFor(() => expect(groupRowNames()).toEqual(["Support", "Finance", "Ops"]));
    await waitFor(() => expect(callsTo("/api/admin/groups/precedence", "PUT")).toHaveLength(1));
    await user.click(screen.getByRole("button", { name: "Move Finance down" }));
    await waitFor(() => expect(callsTo("/api/admin/groups/precedence", "PUT")).toHaveLength(2));
    expect(bodyOf(callsTo("/api/admin/groups/precedence", "PUT")[1])).toEqual({
      group_ids: ["g-sup", "g-ops", "g-fin"],
    });
  });

  it("a move after a failed save is sent too", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    overrides.set("PUT /api/admin/groups/precedence", () =>
      jsonResponse({ detail: "The order changed. Reload and try again." }, 422)
    );
    await user.click(screen.getByRole("button", { name: "Move Ops up" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The order changed");
    await waitFor(() => expect(groupRowNames()).toEqual(["Finance", "Support", "Ops"]));
    overrides.clear();
    await user.click(screen.getByRole("button", { name: "Move Finance down" }));
    await waitFor(() => expect(callsTo("/api/admin/groups/precedence", "PUT")).toHaveLength(2));
    expect(bodyOf(callsTo("/api/admin/groups/precedence", "PUT")[1])).toEqual({
      group_ids: ["g-sup", "g-fin", "g-ops"],
    });
  });

  it("refuses, with the reason and no Delete, when it would remove your own admin rights", async () => {
    const user = userEvent.setup({ delay: null });
    route();
    renderPage();
    await screen.findByText("12 members");
    overrides.set("GET /api/admin/groups/g-fin/delete-preview", () =>
      jsonResponse({ ...PREVIEW, would_remove_own_admin: true })
    );
    await openMenu(user, "Finance", "Delete");
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText(/your own admin rights/)).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Delete" })).not.toBeInTheDocument();
  });
});
