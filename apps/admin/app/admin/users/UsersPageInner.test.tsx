/**
 * Sociable tests for UsersPageInner — the admin Users page (migrated onto the shared primitives).
 *
 * Cluster: UsersPageInner → useClient (real) → fetch (seam).
 * External seams mocked: fetch (URL+method-routed, per docs/claude-roles/CLAUDE-CODER.md's
 * "prefer a URL-routing mockImplementation" rule), next/navigation,
 * navigator.clipboard, sessionStorage (real jsdom storage, just seeded/read).
 *
 * Behaviour verified:
 *   1. Empty state when there are no users.
 *   2. A user row (DataTable) renders email/display name/role/source/status.
 *   3. Typing in the search box re-fetches with a `search` query param.
 *   4. "New user" navigates to /admin/users/new instead of opening a dialog
 *      (`CreateUserModal` deleted).
 *   5. The handoff `/admin/users/new` leaves in sessionStorage (the only
 *      carrier) is read on mount and cleared once that user's
 *      row is fetched and pinned with an InlineRevealBand in its place; Done
 *      clears the band AND the pin and focuses "New user"; no handoff (or
 *      an old-style `?created=` in the URL) pins nothing; a failed fetch
 *      shows a dismissible error and keeps the handoff (Dismiss clears it,
 *      a reload pins again); a reset credential on another row drops the
 *      pin — a pin always has its band — and a pin fetch landing after
 *      such a band is dropped (handoff kept); unmounting mid-fetch keeps
 *      the handoff; Done's focus falls back to the row kebab, then the
 *      search box, when "New user" is disabled.
 *   6. Change role: the kebab's "Change role" opens an InlineEditorBand
 *      under the row (not a dialog); Save is disabled until a different
 *      role is picked; saving updates the row (`ChangeRoleModal` deleted).
 *   7. Reset credential: kebab -> ConfirmModal confirm -> InlineRevealBand
 *      replaces the row; Copy writes the link to the clipboard; Done
 *      restores the normal row (`SetupLinkModal` deleted).
 *   8. Deactivate/Delete flows still confirm via ConfirmModal.
 *   9. auth_sources='oidc' shows the notice,
 *      disables "New user", and disables the kebab's "Reset credential".
 *  10. pagination controls appear only when
 *      `total` exceeds the page size, and Next re-fetches with the right
 *      `offset`.
 *  11. the kebab's "Personas" opens an InlinePanel (no dialog)
 *      listing the user's connected personas; the searchable select offers
 *      only ENABLED, not-yet-connected personas; Connect POSTs and Disconnect
 *      (a row action) DELETEs, each re-listing; a 409 shows inline.
 *  12. the Security profile column shows the user's profile and,
 *      when `profile_warnings > 0`, a warning pill whose tooltip loads and
 *      names the offending entries; the kebab's "Security profile" opens an
 *      InlineEditorBand whose Save PUTs the choice (or null) and re-lists.
 */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { type ReactNode, StrictMode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { UsersPageInner } from "./UsersPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const router = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));
// Mutable so a test can seed an old-style `?created=<id>` — the carrier
// that was dropped — and prove the page ignores it. Reset to `null` in
// `beforeEach` below.
const searchParamCreated = vi.hoisted(() => ({ current: null as string | null }));

vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => "/admin/users",
  useSearchParams: () => ({
    get: (key: string) => (key === "created" ? searchParamCreated.current : null),
  }),
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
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
    usage: { model: false, tokens: false, cost: false },
    month_tokens: 0,
    month_cost_usd: "0",
    month_cost_partial: false,
    ...overrides,
  };
}

/**
 * RowMenu's disabled items follow the APG pattern: `aria-disabled="true"` on a still-FOCUSABLE button,
 * never the native `disabled` attribute — jest-dom's `toBeDisabled()`
 * matcher only checks the latter, so it would (silently, wrongly) call
 * this item enabled. These two helpers are the one place that maps to
 * the real check, so every assertion below agrees with RowMenu.tsx's
 * own contract instead of re-deriving it at each call site.
 */
function expectMenuItemDisabled(item: HTMLElement, reason: string) {
  expect(item).not.toBeDisabled();
  expect(item).toHaveAttribute("aria-disabled", "true");
  expect(item).toHaveAttribute("title", reason);
}

function expectMenuItemEnabled(item: HTMLElement) {
  expect(item).not.toHaveAttribute("aria-disabled");
}

function makePersona(overrides: Record<string, unknown> = {}) {
  return {
    id: "persona-1",
    name: "Finance",
    description: null,
    prompt: "",
    icon_url: null,
    models: [],
    enabled: true,
    skill_count: 0,
    automation_count: 0,
    connected_user_count: 0,
    created_at: "2026-08-31T00:00:00Z",
    ...overrides,
  };
}

function makeConnection(overrides: Record<string, unknown> = {}) {
  return {
    persona_id: "persona-1",
    name: "Finance",
    description: null,
    icon_url: null,
    enabled: true,
    connected_at: "2026-09-23T00:00:00Z",
    ...overrides,
  };
}

/**
 * Extracts the `{id}` path segment from any `/api/admin/users/{id}[...]`
 * URL — every mutating route (`/deactivate`, `/reactivate`, `/role`, and
 * the bare DELETE) shares this exact shape.
 */
function extractUserId(url: string): string | undefined {
  return url.match(/\/api\/admin\/users\/([^/?]+)/)?.[1];
}

/**
 * A STATEFUL mock: `UsersPageInner`
 * now re-lists (`load()`) after every deactivate/reactivate/delete/role
 * change instead of patching the row from that call's own response (a
 * plain `UserAdminResponse` with no `is_last_admin` at all) — so the
 * mock's own `GET /api/admin/users` must reflect the mutation too, the
 * same way a real backend would, or these tests would pass for the
 * WRONG reason (a stale, never-refetched list that happens to already
 * look right). `currentUsers`/`currentTotal` are mutated by each
 * mutating route below and read back by the list route.
 */
function routeFetch(opts: {
  users?: ReturnType<typeof makeUser>[];
  total?: number;
  authSources?: string;
  pinnedUser?: ReturnType<typeof makeUser>;
  /** The signed-in admin's own id, as `GET /api/me` reports it — defaults to an id that never matches any
   * fixture row, so "am I looking at my own row" defaults to false. */
  meId?: string;
  onDeactivate?: () => Response;
  onDelete?: () => Response;
  onChangeRole?: () => Response;
  /** `PATCH /api/admin/users/{id}/debug`. */
  onSetDebug?: () => Response;
  onReset?: () => Response;
  /** `GET /api/admin/personas` (the connect picker's source). */
  personas?: ReturnType<typeof makePersona>[];
  /** Connections per user id, mutated by connect/disconnect. */
  connections?: Record<string, ReturnType<typeof makeConnection>[]>;
  onConnect?: () => Response;
  /** `GET /api/admin/security-profiles`. */
  profiles?: { id: string; name: string }[];
  /** `GET /api/admin/users/{id}/profile-warnings`. */
  profileWarnings?: Record<string, { kind: string; message: string }[]>;
  /** Holds the pinned-row fetch (`GET /api/admin/users/{id}`) until it
   * resolves, so a test can look at the page while it is in flight. */
  pinnedGate?: Promise<void>;
  /** Holds the reset-credential POST until it resolves. */
  resetGate?: Promise<void>;
}) {
  const personas = opts.personas ?? [];
  const connections: Record<string, ReturnType<typeof makeConnection>[]> = {
    ...(opts.connections ?? {}),
  };
  let currentUsers = [...(opts.users ?? [])];
  let currentTotal = opts.total ?? currentUsers.length;
  const authSources = opts.authSources ?? "local";
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url !== "string") return Promise.resolve(jsonResponse([]));

    // Security profiles, assignment and warnings.
    if (url.endsWith("/api/admin/security-profiles") && method === "GET") {
      return Promise.resolve(jsonResponse(opts.profiles ?? []));
    }
    const warnMatch = url.match(/\/api\/admin\/users\/([^/]+)\/profile-warnings$/);
    if (warnMatch && method === "GET") {
      return Promise.resolve(jsonResponse(opts.profileWarnings?.[warnMatch[1]] ?? []));
    }
    const assignMatch = url.match(/\/api\/admin\/users\/([^/]+)\/security-profile$/);
    if (assignMatch && method === "PUT") {
      const body = init?.body ? JSON.parse(init.body as string) : {};
      const pid = body.security_profile_id as string | null;
      const name = (opts.profiles ?? []).find((p) => p.id === pid)?.name ?? null;
      currentUsers = currentUsers.map((u) =>
        u.id === assignMatch[1]
          ? { ...u, security_profile_id: pid, security_profile_name: name, profile_warnings: 0 }
          : u
      );
      return Promise.resolve(jsonResponse(currentUsers.find((u) => u.id === assignMatch[1])));
    }

    // User <-> persona connections, checked before every
    // `/api/admin/users` route below (they all share that prefix).
    if (url.endsWith("/api/admin/personas") && method === "GET") {
      return Promise.resolve(jsonResponse(personas));
    }
    const connMatch = url.match(/\/api\/admin\/users\/([^/]+)\/personas(?:\/([^/?]+))?$/);
    if (connMatch) {
      const [, userId, personaId] = connMatch;
      const current = connections[userId] ?? [];
      if (method === "GET") return Promise.resolve(jsonResponse(current));
      if (method === "POST" && personaId) {
        if (opts.onConnect) return Promise.resolve(opts.onConnect());
        const p = personas.find((x) => x.id === personaId);
        const conn = makeConnection({ persona_id: personaId, name: p?.name ?? personaId });
        connections[userId] = [...current, conn];
        return Promise.resolve(jsonResponse(conn));
      }
      if (method === "DELETE" && personaId) {
        connections[userId] = current.filter((c) => c.persona_id !== personaId);
        return Promise.resolve(new Response(null, { status: 204 }));
      }
    }

    if (url.includes("/api/tenant/config") && method === "GET") {
      return Promise.resolve(
        jsonResponse({
          tenant_name: "Test",
          app_display_name: "Test",
          detailed_view_mode: "default_off",
          primary_color: null,
          welcome_message: null,
          support_email: null,
          min_app_version: null,
          dev_auth_enabled: false,
          auth_sources: authSources,
          oidc: null,
        })
      );
    }
    if (url.includes("/api/admin/roles")) {
      // The roles API is gone — a request here is a bug.
      throw new Error(`unexpected request to the removed roles API: ${method} ${url}`);
    }
    if (url.includes("/api/me") && method === "GET") {
      return Promise.resolve(
        jsonResponse({
          id: opts.meId ?? "the-signed-in-admin",
          email: "dev@collhive.local",
          display_name: "Dev Admin",
          active: true,
          role: "admin",
          last_seen_at: null,
          created_at: "2026-08-31T00:00:00Z",
        })
      );
    }
    if (url.includes("/reset") && method === "POST") {
      const respond = () =>
        opts.onReset
          ? opts.onReset()
          : jsonResponse({ setup_link: "https://collhive.example.com/setup/reset123" });
      return opts.resetGate ? opts.resetGate.then(respond) : Promise.resolve(respond());
    }
    if (url.includes("/deactivate") && method === "POST") {
      if (opts.onDeactivate) return Promise.resolve(opts.onDeactivate());
      const id = extractUserId(url);
      currentUsers = currentUsers.map((u) => (u.id === id ? { ...u, active: false } : u));
      // A deliberately simplified stand-in for the real backend
      // predicate (exhaustively unit/integration-tested in Python —
      // see backend/tests/integration/test_admin_users_service.py) —
      // enough to prove the UI WIRING: a value only a FRESH `GET /api/admin/users` can
      // surface, never the deactivate call's own response.
      const stillActive = currentUsers.filter((u) => u.active);
      if (stillActive.length === 1) {
        currentUsers = currentUsers.map((u) =>
          u.id === stillActive[0].id ? { ...u, is_last_admin: true } : u
        );
      }
      const updated = currentUsers.find((u) => u.id === id) ?? makeUser({ active: false });
      return Promise.resolve(jsonResponse(updated));
    }
    if (url.includes("/reactivate") && method === "POST") {
      const id = extractUserId(url);
      currentUsers = currentUsers.map((u) => (u.id === id ? { ...u, active: true } : u));
      const updated = currentUsers.find((u) => u.id === id) ?? makeUser({ active: true });
      return Promise.resolve(jsonResponse(updated));
    }
    if (url.endsWith("/usage-visibility") && method === "PATCH") {
      const id = extractUserId(url);
      const body = init?.body ? JSON.parse(init.body as string) : {};
      currentUsers = currentUsers.map((u) => (u.id === id ? { ...u, usage: body } : u));
      return Promise.resolve(jsonResponse(currentUsers.find((u) => u.id === id)));
    }
    if (url.endsWith("/debug") && method === "PATCH") {
      if (opts.onSetDebug) return Promise.resolve(opts.onSetDebug());
      const id = extractUserId(url);
      const body = init?.body ? JSON.parse(init.body as string) : {};
      currentUsers = currentUsers.map((u) =>
        u.id === id ? { ...u, debug_enabled: body.debug_enabled === true } : u
      );
      return Promise.resolve(jsonResponse(currentUsers.find((u) => u.id === id)));
    }
    if (url.includes("/role") && method === "PATCH") {
      if (opts.onChangeRole) return Promise.resolve(opts.onChangeRole());
      const id = extractUserId(url);
      const body = init?.body ? JSON.parse(init.body as string) : {};
      const role = body.role as string;
      currentUsers = currentUsers.map((u) => (u.id === id ? { ...u, role } : u));
      const updated = currentUsers.find((u) => u.id === id) ?? makeUser({ role });
      return Promise.resolve(jsonResponse(updated));
    }
    // A single-user fetch (`GET /api/admin/users/{id}` — the pinned-row
    // fetch after create) must be
    // checked BEFORE the collection route below: both match
    // `.includes("/api/admin/users")`, and only the trailing-segment
    // shape distinguishes them.
    if (/\/api\/admin\/users\/[^/?]+(\?.*)?$/.test(url) && method === "GET") {
      const respond = () =>
        opts.pinnedUser && extractUserId(url) === opts.pinnedUser.id
          ? jsonResponse(opts.pinnedUser)
          : new Response(null, { status: 404 });
      return opts.pinnedGate ? opts.pinnedGate.then(respond) : Promise.resolve(respond());
    }
    if (url.includes("/api/admin/users") && method === "GET") {
      return Promise.resolve(jsonResponse({ items: currentUsers, total: currentTotal }));
    }
    if (method === "DELETE") {
      if (opts.onDelete) return Promise.resolve(opts.onDelete());
      const id = extractUserId(url);
      currentUsers = currentUsers.filter((u) => u.id !== id);
      currentTotal = Math.max(0, currentTotal - 1);
      return Promise.resolve(new Response(null, { status: 204 }));
    }
    return Promise.resolve(jsonResponse({}));
  });
}

/** The handoff `/admin/users/new` writes (`PENDING_REVEAL_KEY`) — the only
 * carrier of the just-created user's id and link. */
const HANDOFF_KEY = "collhive_admin_users_pending_reveal";

function seedHandoff(userId = "user-1") {
  sessionStorage.setItem(
    HANDOFF_KEY,
    JSON.stringify({
      userId,
      link: "https://collhive.example.com/setup/fresh123",
      email: "jordan@company.com",
    })
  );
}

/** Ids of every single-user `GET /api/admin/users/{id}` the page made —
 * the pinned-row fetch (the list, `/personas`, `/profile-warnings` and
 * mutation routes don't match). */
function getUserCalls(): string[] {
  return fetchStub.mock.calls
    .filter(
      ([url, init]) =>
        typeof url === "string" &&
        ((init as RequestInit | undefined)?.method ?? "GET").toUpperCase() === "GET" &&
        /\/api\/admin\/users\/[^/?]+(\?.*)?$/.test(url)
    )
    .map(([url]) => extractUserId(url as string) as string);
}

const PINNED_SELECTOR = '[data-agent-id="users-pinned-created-row"]';

async function findPinnedSection(): Promise<HTMLElement> {
  await waitFor(() => expect(document.querySelector(PINNED_SELECTOR)).not.toBeNull());
  return document.querySelector(PINNED_SELECTOR) as HTMLElement;
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <UsersPageInner />
    </Wrapper>
  );
}

beforeEach(() => {
  cleanup();
  fetchStub.mockReset();
  router.push.mockReset();
  searchParamCreated.current = null;
  router.replace.mockReset();
  localStorage.clear();
  sessionStorage.clear();
});

describe("UsersPageInner — list", () => {
  it("shows the empty state when there are no users", async () => {
    routeFetch({ users: [] });
    renderPage();
    expect(await screen.findByText("No users found.")).toBeInTheDocument();
  });

  it("renders a user row with email, role, source, and status", async () => {
    routeFetch({ users: [makeUser()] });
    renderPage();

    expect(await screen.findByText("Jordan Rivera")).toBeInTheDocument();
    const rowEl = document.querySelector('[data-agent-id="user-1"]') as HTMLElement;
    expect(rowEl).toBeTruthy();
    expect(within(rowEl).getByText("jordan@company.com")).toBeInTheDocument();
    expect(within(rowEl).getByText("User")).toBeInTheDocument();
    expect(within(rowEl).getByText("Local")).toBeInTheDocument();
    expect(within(rowEl).getByText("Active")).toBeInTheDocument();
  });

  it("typing in search re-fetches with a search query param", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    fetchStub.mockClear();
    await user.type(screen.getByPlaceholderText("Search by email or name…"), "jordan");

    await waitFor(() => {
      const calledWithSearch = fetchStub.mock.calls.some(
        (call) => typeof call[0] === "string" && call[0].includes("search=jordan")
      );
      expect(calledWithSearch).toBe(true);
    });
  });
});

describe("UsersPageInner — create is a route, not a dialog", () => {
  it("New user navigates to /admin/users/new", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [] });
    renderPage();
    await screen.findByText("No users found.");

    await user.click(screen.getByRole("button", { name: /New user/i }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(router.push).toHaveBeenCalledWith("/admin/users/new");
  });

  it("pins the handed-off user's row with the InlineRevealBand on mount (regardless of the main list), clearing the handoff only once the fetch succeeds", async () => {
    seedHandoff();
    // The main list does NOT include user-1 at all — proving the pinned
    // row (fetched independently via GET /api/admin/users/{id}) is what
    // makes it visible, not a lucky page/filter match.
    let releasePinned: () => void = () => {};
    const pinnedGate = new Promise<void>((resolve) => {
      releasePinned = resolve;
    });
    routeFetch({
      users: [makeUser({ id: "user-99", display_name: "Someone Else" })],
      pinnedUser: makeUser(),
      pinnedGate,
    });
    renderPage();

    // Still in storage while the pinned fetch is in flight — the link is
    // not on screen yet, so nothing may lose it.
    await waitFor(() => expect(getUserCalls()).toEqual(["user-1"]));
    expect(sessionStorage.getItem(HANDOFF_KEY)).toBeTruthy();
    expect(screen.queryByText("Setup link")).not.toBeInTheDocument();

    await act(async () => {
      releasePinned();
    });
    const pinned = await findPinnedSection();
    // Read-once: gone the moment the link is on screen, so a reload or
    // the next visit pins nothing.
    expect(sessionStorage.getItem(HANDOFF_KEY)).toBeNull();
    expect(within(pinned).getByText("Setup link")).toBeInTheDocument();
    expect(
      within(pinned).getByDisplayValue("https://collhive.example.com/setup/fresh123")
    ).toBeInTheDocument();
  });

  it("Done clears the band AND the pinned row, and returns focus to New user", async () => {
    const user = userEvent.setup();
    seedHandoff();
    routeFetch({
      users: [makeUser({ id: "user-99", display_name: "Someone Else" })],
      pinnedUser: makeUser(),
    });
    renderPage();

    const pinned = await findPinnedSection();
    expect(within(pinned).getByText("Setup link")).toBeInTheDocument();

    await user.click(within(pinned).getByRole("button", { name: "Done" }));
    expect(screen.queryByText("Setup link")).not.toBeInTheDocument();
    // The pin is gone, not merely its band: no pinned section, and the
    // just-created user (off this page of the main list) is nowhere.
    expect(document.querySelector(PINNED_SELECTOR)).toBeNull();
    expect(screen.queryByText("Jordan Rivera")).not.toBeInTheDocument();
    // The row's own kebab left the DOM with the pin — focus goes to the
    // "New user" button instead (the focus-return rule).
    await waitFor(() => expect(screen.getByRole("button", { name: /New user/i })).toHaveFocus());
  });

  it("after Done, the pinned user shows up as an ordinary row when it is on the main list's page", async () => {
    const user = userEvent.setup();
    seedHandoff();
    routeFetch({
      users: [makeUser(), makeUser({ id: "user-2", display_name: "Other Person" })],
      pinnedUser: makeUser(),
    });
    renderPage();

    const pinned = await findPinnedSection();
    await screen.findByText("Other Person");
    await user.click(within(pinned).getByRole("button", { name: "Done" }));
    expect(document.querySelector(PINNED_SELECTOR)).toBeNull();
    // Back in the main table, exactly once.
    const mainTable = screen.getByRole("table", { name: "Users" });
    expect(within(mainTable).getAllByText("Jordan Rivera")).toHaveLength(1);
    expect(await screen.findByText("1–2 of 2")).toBeInTheDocument();
  });

  it("with no handoff, nothing is fetched or pinned", async () => {
    routeFetch({ users: [makeUser()], pinnedUser: makeUser() });
    renderPage();

    await screen.findByText("Jordan Rivera");
    expect(getUserCalls()).toEqual([]);
    expect(document.querySelector(PINNED_SELECTOR)).toBeNull();
    expect(screen.queryByText("Setup link")).not.toBeInTheDocument();
  });

  it("a second mount after the handoff was consumed pins nothing", async () => {
    seedHandoff();
    routeFetch({
      users: [makeUser({ id: "user-99", display_name: "Someone Else" })],
      pinnedUser: makeUser(),
    });
    renderPage();
    await findPinnedSection();

    // Navigate away and back (unmount + a fresh mount): the handoff was
    // read once, so the new mount finds nothing.
    cleanup();
    fetchStub.mockClear();
    renderPage();
    await screen.findByText("Someone Else");
    expect(getUserCalls()).toEqual([]);
    expect(document.querySelector(PINNED_SELECTOR)).toBeNull();
  });

  it("an old-style ?created=<id> in the URL is ignored — no fetch, no pin", async () => {
    searchParamCreated.current = "user-1";
    window.history.replaceState(null, "", "/admin/users?created=user-1");
    try {
      routeFetch({
        users: [makeUser({ id: "user-99", display_name: "Someone Else" })],
        pinnedUser: makeUser(),
      });
      renderPage();

      await screen.findByText("Someone Else");
      expect(getUserCalls()).toEqual([]);
      expect(document.querySelector(PINNED_SELECTOR)).toBeNull();
      expect(screen.queryByText("Jordan Rivera")).not.toBeInTheDocument();
    } finally {
      window.history.replaceState(null, "", "/");
    }
  });

  it("pins and reveals under <StrictMode> too — the double mount firing doesn't lose the handoff", async () => {
    seedHandoff();
    routeFetch({
      users: [makeUser({ id: "user-99", display_name: "Someone Else" })],
      pinnedUser: makeUser(),
    });
    localStorage.setItem("collhive_token", "test-token");
    render(
      <StrictMode>
        <Wrapper>
          <UsersPageInner />
        </Wrapper>
      </StrictMode>
    );

    const pinned = await findPinnedSection();
    expect(
      within(pinned).getByDisplayValue("https://collhive.example.com/setup/fresh123")
    ).toBeInTheDocument();
    expect(sessionStorage.getItem(HANDOFF_KEY)).toBeNull();
  });

  it("a handed-off id that fails to fetch shows a dismissible error band and keeps the handoff; Dismiss clears it", async () => {
    const user = userEvent.setup();
    seedHandoff("missing-user");
    routeFetch({ users: [makeUser()] });
    renderPage();

    await screen.findByText("Jordan Rivera");
    expect(await screen.findByText("This user could not be loaded.")).toBeInTheDocument();
    // The one-time link is never lost to a failed fetch — a reload retries.
    expect(sessionStorage.getItem(HANDOFF_KEY)).toBeTruthy();
    expect(document.querySelector(PINNED_SELECTOR)).toBeNull();

    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText("This user could not be loaded.")).not.toBeInTheDocument();
    expect(sessionStorage.getItem(HANDOFF_KEY)).toBeNull();
  });

  it("a pin fetch landing after another row's reset band took the reveal slot neither pins nor replaces that band, and keeps the handoff", async () => {
    const user = userEvent.setup();
    seedHandoff();
    let releasePinned: () => void = () => {};
    const pinnedGate = new Promise<void>((resolve) => {
      releasePinned = resolve;
    });
    routeFetch({
      users: [makeUser({ id: "user-2", display_name: "Other Person" })],
      pinnedUser: makeUser(),
      pinnedGate,
    });
    renderPage();

    await waitFor(() => expect(getUserCalls()).toEqual(["user-1"]));
    await screen.findByText("Other Person");
    // While the pin fetch is still in flight, reset Other Person's
    // credential — its one-time link is now on screen.
    await user.click(screen.getByRole("button", { name: "Actions for Other Person" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset credential" }));
    const dialog = await screen.findByRole("dialog");
    await act(async () => {
      await user.click(within(dialog).getByRole("button", { name: "Reset" }));
    });
    expect(
      await screen.findByDisplayValue("https://collhive.example.com/setup/reset123")
    ).toBeInTheDocument();

    await act(async () => {
      releasePinned();
      await pinnedGate;
    });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0));
    });

    expect(
      screen.getByDisplayValue("https://collhive.example.com/setup/reset123")
    ).toBeInTheDocument();
    expect(
      screen.queryByDisplayValue("https://collhive.example.com/setup/fresh123")
    ).not.toBeInTheDocument();
    expect(document.querySelector(PINNED_SELECTOR)).toBeNull();
    expect(sessionStorage.getItem(HANDOFF_KEY)).toBeTruthy();
  });

  it("a pin fetch resolving after the reset's state update but before React commits it still sees the slot taken", async () => {
    const user = userEvent.setup();
    seedHandoff();
    let releaseReset: () => void = () => {};
    const resetGate = new Promise<void>((resolve) => {
      releaseReset = resolve;
    });
    // The pin GET resolves a few microtask hops AFTER the reset POST — so
    // its `.then` runs once `onResetDone` has called `setRevealRowId`, but
    // (all of it inside one `act`) before React has re-rendered.
    const pinnedGate = resetGate.then(async () => {
      for (let i = 0; i < 50; i++) await Promise.resolve();
    });
    routeFetch({
      users: [makeUser({ id: "user-2", display_name: "Other Person" })],
      pinnedUser: makeUser(),
      pinnedGate,
      resetGate,
    });
    renderPage();

    await waitFor(() => expect(getUserCalls()).toEqual(["user-1"]));
    await screen.findByText("Other Person");
    await user.click(screen.getByRole("button", { name: "Actions for Other Person" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset credential" }));
    const dialog = await screen.findByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Reset" }));

    await act(async () => {
      releaseReset();
      await pinnedGate;
      for (let i = 0; i < 50; i++) await Promise.resolve();
    });

    expect(
      await screen.findByDisplayValue("https://collhive.example.com/setup/reset123")
    ).toBeInTheDocument();
    expect(
      screen.queryByDisplayValue("https://collhive.example.com/setup/fresh123")
    ).not.toBeInTheDocument();
    expect(document.querySelector(PINNED_SELECTOR)).toBeNull();
    expect(sessionStorage.getItem(HANDOFF_KEY)).toBeTruthy();
  });

  it("unmounting before the pin fetch lands leaves the handoff in storage", async () => {
    seedHandoff();
    let releasePinned: () => void = () => {};
    const pinnedGate = new Promise<void>((resolve) => {
      releasePinned = resolve;
    });
    routeFetch({
      users: [makeUser({ id: "user-99", display_name: "Someone Else" })],
      pinnedUser: makeUser(),
      pinnedGate,
    });
    renderPage();
    await waitFor(() => expect(getUserCalls()).toEqual(["user-1"]));

    cleanup();
    await act(async () => {
      releasePinned();
      await pinnedGate;
      await new Promise((r) => setTimeout(r, 0));
    });

    // The cancelled fetch set nothing and cleared nothing — the next mount
    // still has the one-time link to pin.
    expect(sessionStorage.getItem(HANDOFF_KEY)).toBeTruthy();
    expect(document.querySelector(PINNED_SELECTOR)).toBeNull();
  });

  it("with New user disabled, Done on the pin focuses the user's kebab in the main table when they are on the page shown", async () => {
    const user = userEvent.setup();
    seedHandoff();
    routeFetch({
      users: [makeUser(), makeUser({ id: "user-2", display_name: "Other Person" })],
      pinnedUser: makeUser(),
      authSources: "oidc",
    });
    renderPage();

    const pinned = await findPinnedSection();
    await screen.findByText("Other Person");
    await waitFor(() => expect(screen.getByRole("button", { name: /New user/i })).toBeDisabled());
    await user.click(within(pinned).getByRole("button", { name: "Done" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Actions for Jordan Rivera" })).toHaveFocus()
    );
  });

  it("with New user disabled and the user off the page shown, Done on the pin focuses the search box, never <body>", async () => {
    const user = userEvent.setup();
    seedHandoff();
    routeFetch({
      users: [makeUser({ id: "user-99", display_name: "Someone Else" })],
      pinnedUser: makeUser(),
      authSources: "oidc",
    });
    renderPage();

    const pinned = await findPinnedSection();
    await screen.findByText("Someone Else");
    await waitFor(() => expect(screen.getByRole("button", { name: /New user/i })).toBeDisabled());
    await user.click(within(pinned).getByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.getByLabelText("Search users")).toHaveFocus());
  });

  it("a reload after a failed fetch pins again from the same handoff, link intact", async () => {
    seedHandoff();
    // First mount: the single-user fetch fails (no pinned user -> 404).
    routeFetch({ users: [makeUser({ id: "user-99", display_name: "Someone Else" })] });
    renderPage();
    expect(await screen.findByText("This user could not be loaded.")).toBeInTheDocument();

    // Reload (unmount + a fresh mount) with the backend answering again.
    cleanup();
    fetchStub.mockReset();
    routeFetch({
      users: [makeUser({ id: "user-99", display_name: "Someone Else" })],
      pinnedUser: makeUser(),
    });
    renderPage();

    const pinned = await findPinnedSection();
    expect(
      within(pinned).getByDisplayValue("https://collhive.example.com/setup/fresh123")
    ).toBeInTheDocument();
    expect(screen.queryByText("This user could not be loaded.")).not.toBeInTheDocument();
    expect(sessionStorage.getItem(HANDOFF_KEY)).toBeNull();
  });

  it("a reset credential on another row takes the reveal slot and drops the pin — a pin always has its band", async () => {
    const user = userEvent.setup();
    seedHandoff();
    routeFetch({
      users: [makeUser(), makeUser({ id: "user-2", display_name: "Other Person" })],
      pinnedUser: makeUser(),
    });
    renderPage();

    await findPinnedSection();
    await screen.findByText("Other Person");
    await user.click(screen.getByRole("button", { name: "Actions for Other Person" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset credential" }));
    const dialog = await screen.findByRole("dialog");
    await act(async () => {
      await user.click(within(dialog).getByRole("button", { name: "Reset" }));
    });

    // The band is now Other Person's; the pin is gone and the new user is
    // an ordinary main-table row, where the list's sort puts them.
    await waitFor(() =>
      expect(
        screen.getByDisplayValue("https://collhive.example.com/setup/reset123")
      ).toBeInTheDocument()
    );
    expect(document.querySelector(PINNED_SELECTOR)).toBeNull();
    const mainTable = screen.getByRole("table", { name: "Users" });
    expect(within(mainTable).getByText("Jordan Rivera")).toBeInTheDocument();
    expect(screen.getAllByText("Setup link")).toHaveLength(1);

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(document.querySelector(PINNED_SELECTOR)).toBeNull();
    expect(screen.queryByText("Setup link")).not.toBeInTheDocument();
    expect(within(mainTable).getByText("Jordan Rivera")).toBeInTheDocument();
    expect(within(mainTable).getByText("Other Person")).toBeInTheDocument();
  });

  it("when the pinned user is ALSO one of the main table's own rows, the pinned table's footer stays honest and the main table's total drops by exactly one", async () => {
    seedHandoff();
    // user-1 (the pinned user) is deliberately ALSO present in the main
    // list's own fetched page — the case the fix guards, distinct from
    // the test above where the pinned user is off-page entirely.
    routeFetch({
      users: [makeUser(), makeUser({ id: "user-2", display_name: "Other Person" })],
      total: 5,
      pinnedUser: makeUser(),
    });
    renderPage();

    await findPinnedSection();
    await screen.findByText("Other Person");
    // Jordan Rivera (user-1) is never duplicated into the main table —
    // the pinned single-row table shows the reveal band in its place.
    expect(screen.queryByText("Jordan Rivera")).not.toBeInTheDocument();
    // The pinned table's own footer is suppressed (hideFooter) — only
    // the main table's footer renders, and it must not claim a row
    // that isn't really in it: total 5, minus the 1 row pulled out to
    // the pinned table above = 4.
    expect(await screen.findByText("1–4 of 4")).toBeInTheDocument();
  });
});

describe("UsersPageInner — change role is an InlineEditorBand", () => {
  it("opens under the row via the kebab, offers exactly Admin and User, disables Save until changed, and saves", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Change role" }));

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    const select = screen.getByLabelText("Change role");
    expect(select).toHaveValue("user");
    // A fixed two-value role, no roles list fetched.
    expect(
      within(select)
        .getAllByRole("option")
        .map((o) => [(o as HTMLOptionElement).value, o.textContent])
    ).toEqual([
      ["user", "User"],
      ["admin", "Admin"],
    ]);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();

    await user.selectOptions(select, "admin");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();

    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save" }));
    });

    const patch = fetchStub.mock.calls.find(
      ([url, init]) =>
        typeof url === "string" &&
        url.endsWith("/api/admin/users/user-1/role") &&
        (init as RequestInit | undefined)?.method === "PATCH"
    );
    expect(JSON.parse((patch?.[1] as RequestInit).body as string)).toEqual({ role: "admin" });

    await waitFor(() => {
      const rowEl = document.querySelector('[data-agent-id="user-1"]') as HTMLElement;
      expect(within(rowEl).getByText("Admin")).toBeInTheDocument();
    });
    // Focus returns to the row's own kebab trigger after a successful
    // Save — matching what a dialog's
    // own focus-restore would have done.
    expect(screen.getByRole("button", { name: "Actions for Jordan Rivera" })).toHaveFocus();
  });

  it("Cancel dismisses the band without saving and returns focus to the row's kebab", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Change role" }));
    expect(screen.getByLabelText("Change role")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Change role")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Actions for Jordan Rivera" })).toHaveFocus();
  });

  it("Escape cancels the band", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Change role" }));
    const select = screen.getByLabelText("Change role");
    expect(select).toHaveFocus();

    await user.keyboard("{Escape}");
    expect(screen.queryByLabelText("Change role")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Actions for Jordan Rivera" })).toHaveFocus();
  });
});

describe("UsersPageInner — role is the fixed admin/user enum", () => {
  it("shows a demote refusal (409) inline in the band, not as a dialog", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [makeUser({ role: "admin" })],
      onChangeRole: () =>
        jsonResponse(
          { detail: "Cannot change this user's role: it would leave no active admin users." },
          409
        ),
    });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Change role" }));
    await user.selectOptions(screen.getByLabelText("Change role"), "user");
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save" }));
    });

    expect(
      await screen.findByText(
        "Cannot change this user's role: it would leave no active admin users."
      )
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Change role")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("the role filter offers Admin/User and re-fetches with role=<value>", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    const filter = screen.getByLabelText("Filter by role");
    expect(
      within(filter)
        .getAllByRole("option")
        .map((o) => (o as HTMLOptionElement).value)
    ).toEqual(["", "user", "admin"]);

    fetchStub.mockClear();
    await user.selectOptions(filter, "admin");
    await waitFor(() => {
      const listed = fetchStub.mock.calls.some(
        ([url]) =>
          typeof url === "string" && url.includes("/api/admin/users?") && url.includes("role=admin")
      );
      expect(listed).toBe(true);
    });
  });
});

describe("UsersPageInner — reset credential: confirm then InlineRevealBand", () => {
  it("confirms via ConfirmModal, then reveals the setup link in place of the row, and Done restores it", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    routeFetch({ users: [makeUser()] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Reset credential" }));

    const dialog = await screen.findByRole("dialog");
    await act(async () => {
      await user.click(within(dialog).getByRole("button", { name: "Reset" }));
    });

    expect(await screen.findByText("Setup link")).toBeInTheDocument();
    expect(
      screen.getByDisplayValue("https://collhive.example.com/setup/reset123")
    ).toBeInTheDocument();
    expect(screen.queryByText("Jordan Rivera")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Copy/i }));
    expect(writeText).toHaveBeenCalledWith("https://collhive.example.com/setup/reset123");

    await user.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByText("Setup link")).not.toBeInTheDocument();
    expect(screen.getByText("Jordan Rivera")).toBeInTheDocument();
    // Focus returns to the row's own kebab trigger — the same contract every inline surface's
    // Done/Cancel/Save now follows. Deferred a tick (the kebab isn't
    // back in the DOM until React re-renders the plain row), so this
    // waits for it.
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Actions for Jordan Rivera" })).toHaveFocus()
    );
  });

  it("the link is focused on mount, so keyboard-only Copy/Done is reachable without a mouse", async () => {
    routeFetch({ users: [makeUser()] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    fireEvent.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Reset credential" }));
    const dialog = await screen.findByRole("dialog");
    await act(async () => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Reset" }));
    });

    await screen.findByText("Setup link");
    expect(screen.getByDisplayValue("https://collhive.example.com/setup/reset123")).toHaveFocus();
  });
});

describe("UsersPageInner — deactivate", () => {
  it("deactivating a user flips its status to Inactive", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Deactivate" }));
    const dialog = await screen.findByRole("dialog");
    await act(async () => {
      await user.click(within(dialog).getByRole("button", { name: "Deactivate" }));
    });

    await waitFor(() => {
      const rowEl = document.querySelector('[data-agent-id="user-1"]') as HTMLElement;
      expect(within(rowEl).getByText("Inactive")).toBeInTheDocument();
    });
  });
});

describe("UsersPageInner — delete", () => {
  it("deleting a user removes its row", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    await act(async () => {
      await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    });

    await waitFor(() => expect(screen.queryByText("Jordan Rivera")).not.toBeInTheDocument());
  });
});

describe("UsersPageInner — last admin able to sign in", () => {
  it("disables Delete, Deactivate, and Change role with the reason when the row is the only admin able to sign in", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser({ is_last_admin: true })] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));

    const reason = "The only admin able to sign in cannot be removed — add another admin first";
    const changeRole = screen.getByRole("menuitem", { name: "Change role" });
    const deactivate = screen.getByRole("menuitem", { name: "Deactivate" });
    const del = screen.getByRole("menuitem", { name: "Delete" });

    expectMenuItemDisabled(changeRole, reason);
    expectMenuItemDisabled(deactivate, reason);
    expectMenuItemDisabled(del, reason);

    // Reset credential is this account's own recovery path — never
    // gated on is_last_admin.
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Reset credential" }));
  });

  it("leaves Delete, Deactivate, and Change role enabled when the row is NOT the only admin able to sign in", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [
        makeUser({ is_last_admin: false }),
        makeUser({ id: "user-2", display_name: "Second Admin", is_last_admin: false }),
      ],
    });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));

    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Change role" }));
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Deactivate" }));
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Delete" }));
  });

  it("treats a row missing is_last_admin entirely (the shape of the pinned just-created row, whose GET /api/admin/users/{id} carries no such field) as not the last admin", async () => {
    const user = userEvent.setup();
    // The pinned row always carries its reveal band (Done
    // removes both), so its kebab is not reachable in the ordinary flow —
    // the predicate under test (`is_last_admin === true`) is the same for
    // every row, so a list row of the pinned row's shape exercises it.
    const row = makeUser() as Record<string, unknown>;
    delete row.is_last_admin;
    routeFetch({ users: [row as ReturnType<typeof makeUser>] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Delete" }));
  });

  it("deactivating one admin re-lists, so the OTHER admin's is_last_admin — only knowable via a fresh GET, never the deactivate call's own response — disables their Delete/Deactivate/Change role too", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [
        makeUser({ id: "user-1", display_name: "Jordan Rivera", is_last_admin: false }),
        makeUser({ id: "user-2", display_name: "Second Admin", is_last_admin: false }),
      ],
    });
    renderPage();
    await screen.findByText("Jordan Rivera");
    await screen.findByText("Second Admin");

    // Before: user-2 is fully unrestricted.
    await user.click(
      within(document.querySelector('[data-agent-id="user-2"]') as HTMLElement).getByRole(
        "button",
        { name: "Actions for Second Admin" }
      )
    );
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Delete" }));
    await user.keyboard("{Escape}");

    // Deactivate user-1 via its own kebab + ConfirmModal.
    await user.click(
      within(document.querySelector('[data-agent-id="user-1"]') as HTMLElement).getByRole(
        "button",
        { name: "Actions for Jordan Rivera" }
      )
    );
    await user.click(screen.getByRole("menuitem", { name: "Deactivate" }));
    const dialog = await screen.findByRole("dialog");
    await act(async () => {
      await user.click(within(dialog).getByRole("button", { name: "Deactivate" }));
    });

    // After: a fresh list (`load()`, not `replaceUser` with the
    // deactivate call's own — user-1-shaped — response) now reports
    // user-2 as the platform's only remaining admin able to sign in,
    // WITHOUT a page reload.
    await waitFor(() => {
      const row1 = document.querySelector('[data-agent-id="user-1"]') as HTMLElement;
      expect(within(row1).getByText("Inactive")).toBeInTheDocument();
    });
    await user.click(
      within(document.querySelector('[data-agent-id="user-2"]') as HTMLElement).getByRole(
        "button",
        { name: "Actions for Second Admin" }
      )
    );
    expectMenuItemDisabled(
      screen.getByRole("menuitem", { name: "Delete" }),
      "The only admin able to sign in cannot be removed — add another admin first"
    );
  });

  it("disables Change role, Deactivate, and Delete (with their own reason) for the BOOTSTRAP ADMIN's row", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser({ is_bootstrap_admin: true })] });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));

    const reason =
      "The bootstrap admin's account can't be deactivated, deleted, or moved off the admin role.";
    expectMenuItemDisabled(screen.getByRole("menuitem", { name: "Change role" }), reason);
    expectMenuItemDisabled(screen.getByRole("menuitem", { name: "Deactivate" }), reason);
    expectMenuItemDisabled(screen.getByRole("menuitem", { name: "Delete" }), reason);
    // Reset credential is unaffected — the bootstrap admin's own
    // recovery path is exactly what it's FOR.
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Reset credential" }));
  });

  it("disables Change role, Deactivate, and Delete (with their own reason) for the SIGNED-IN ADMIN'S OWN row", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()], meId: "user-1" });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));

    const reason = "You can't deactivate, delete, or change your own role.";
    expectMenuItemDisabled(screen.getByRole("menuitem", { name: "Change role" }), reason);
    expectMenuItemDisabled(screen.getByRole("menuitem", { name: "Deactivate" }), reason);
    expectMenuItemDisabled(screen.getByRole("menuitem", { name: "Delete" }), reason);
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Reset credential" }));
  });

  it("leaves an ordinary row (not last-admin, not bootstrap, not self) fully unrestricted", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()], meId: "someone-else" });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));

    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Change role" }));
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Deactivate" }));
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Delete" }));
  });
});

describe("UsersPageInner — local sign-in disabled", () => {
  it("shows a notice and disables New user + the kebab's Reset credential when auth_sources is oidc", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()], authSources: "oidc" });
    renderPage();

    expect(await screen.findByText("Jordan Rivera")).toBeInTheDocument();
    expect(await screen.findByText(/Local sign-in is disabled/)).toBeInTheDocument();

    expect(screen.getByRole("button", { name: /New user/i })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    expectMenuItemDisabled(
      screen.getByRole("menuitem", { name: "Reset credential" }),
      "Local sign-in is disabled for this workspace."
    );
  });

  it("shows neither the notice nor disabled controls when auth_sources is local", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()], authSources: "local" });
    renderPage();

    await screen.findByText("Jordan Rivera");
    expect(screen.queryByText(/Local sign-in is disabled/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /New user/i })).not.toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Reset credential" }));
  });
});

describe("UsersPageInner — pagination", () => {
  it("shows no pager when total fits on one page", async () => {
    routeFetch({ users: [makeUser()], total: 1 });
    renderPage();
    await screen.findByText("Jordan Rivera");

    expect(screen.getByText("1–1 of 1")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Next page" })).toBeDisabled();
  });

  it("Next re-fetches with an offset", async () => {
    routeFetch({ users: [makeUser()], total: 75 });
    renderPage();
    await screen.findByText("Jordan Rivera");

    const nextBtn = screen.getByRole("button", { name: "Next page" });
    expect(nextBtn).toBeEnabled();
    expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();

    fetchStub.mockClear();
    await act(async () => {
      nextBtn.click();
    });

    await waitFor(() => {
      const calledWithOffset = fetchStub.mock.calls.some(
        (call) => typeof call[0] === "string" && call[0].includes("offset=50")
      );
      expect(calledWithOffset).toBe(true);
    });
  });
});

describe("UsersPageInner — Personas panel", () => {
  const PERSONAS = [
    makePersona({ id: "p-finance", name: "Finance" }),
    makePersona({ id: "p-legal", name: "Legal" }),
    makePersona({ id: "p-hr", name: "HR" }),
    makePersona({ id: "p-off", name: "Retired", enabled: false }),
  ];

  async function openPanel(user: ReturnType<typeof userEvent.setup>) {
    await screen.findByText("Jordan Rivera");
    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Personas" }));
    return await screen.findByRole("region", { name: "Personas for Jordan Rivera" });
  }

  it("opens an inline panel (no dialog) listing the connected personas", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [makeUser()],
      personas: PERSONAS,
      connections: { "user-1": [makeConnection({ persona_id: "p-finance", name: "Finance" })] },
    });
    renderPage();
    const panel = await openPanel(user);

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    const list = await within(panel).findByRole("list", {
      name: "Personas connected to Jordan Rivera",
    });
    expect(within(list).getByText("Finance")).toBeInTheDocument();
    expect(within(list).getByRole("button", { name: "Disconnect Finance" })).toBeInTheDocument();
  });

  it("the searchable select offers only enabled personas the user isn't connected to", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [makeUser()],
      personas: PERSONAS,
      connections: { "user-1": [makeConnection({ persona_id: "p-finance", name: "Finance" })] },
    });
    renderPage();
    const panel = await openPanel(user);

    await user.click(within(panel).getByRole("combobox"));
    const options = within(panel)
      .getAllByRole("option")
      .map((o) => o.textContent);
    expect(options).toEqual(["Legal", "HR"]);

    // Typing filters the options (the "searchable" half).
    await user.type(within(panel).getByRole("combobox"), "le");
    expect(
      within(panel)
        .getAllByRole("option")
        .map((o) => o.textContent)
    ).toEqual(["Legal"]);
  });

  it("Connect POSTs the picked persona and re-lists; it then appears with a Disconnect action", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()], personas: PERSONAS, connections: {} });
    renderPage();
    const panel = await openPanel(user);
    expect(await within(panel).findByText("Not connected to any persona yet.")).toBeInTheDocument();

    const connect = within(panel).getByRole("button", { name: /Connect/ });
    expect(connect).toBeDisabled();
    await user.click(within(panel).getByRole("combobox"));
    await user.click(within(panel).getByRole("option", { name: "Legal" }));
    await user.click(connect);

    await waitFor(() =>
      expect(
        fetchStub.mock.calls.some(
          ([url, init]) =>
            typeof url === "string" &&
            url.endsWith("/api/admin/users/user-1/personas/p-legal") &&
            (init as RequestInit | undefined)?.method === "POST"
        )
      ).toBe(true)
    );
    expect(
      await within(panel).findByRole("button", { name: "Disconnect Legal" })
    ).toBeInTheDocument();
  });

  it("Disconnect (a row action) DELETEs the connection and removes it from the list", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [makeUser()],
      personas: PERSONAS,
      connections: {
        "user-1": [
          makeConnection({ persona_id: "p-finance", name: "Finance" }),
          makeConnection({ persona_id: "p-legal", name: "Legal" }),
        ],
      },
    });
    renderPage();
    const panel = await openPanel(user);

    await user.click(await within(panel).findByRole("button", { name: "Disconnect Finance" }));

    await waitFor(() =>
      expect(
        within(panel).queryByRole("button", { name: "Disconnect Finance" })
      ).not.toBeInTheDocument()
    );
    expect(within(panel).getByRole("button", { name: "Disconnect Legal" })).toBeInTheDocument();
    expect(
      fetchStub.mock.calls.some(
        ([url, init]) =>
          typeof url === "string" &&
          url.endsWith("/api/admin/users/user-1/personas/p-finance") &&
          (init as RequestInit | undefined)?.method === "DELETE"
      )
    ).toBe(true);
  });

  it("shows a 409 from Connect inline, in the panel", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [makeUser()],
      personas: PERSONAS,
      connections: {},
      onConnect: () => jsonResponse({ detail: "The dev-auth-bypass seed user is hidden." }, 409),
    });
    renderPage();
    const panel = await openPanel(user);

    await user.click(await within(panel).findByRole("combobox"));
    await user.click(within(panel).getByRole("option", { name: "HR" }));
    await user.click(within(panel).getByRole("button", { name: /Connect/ }));

    const alert = await within(panel).findByRole("alert");
    expect(alert).toHaveTextContent("The dev-auth-bypass seed user is hidden.");
  });

  it("a disabled persona the user is still connected to is listed with a Disabled pill", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [makeUser()],
      personas: PERSONAS,
      connections: {
        "user-1": [makeConnection({ persona_id: "p-off", name: "Retired", enabled: false })],
      },
    });
    renderPage();
    const panel = await openPanel(user);
    const list = await within(panel).findByRole("list");
    expect(within(list).getByText("Retired")).toBeInTheDocument();
    expect(within(list).getByText("Disabled")).toBeInTheDocument();
  });
});

describe("UsersPageInner — security profile column, warning pill and band", () => {
  it("shows the profile and a warning pill whose tooltip names the offending entries", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [
        makeUser({
          security_profile_id: "prof-1",
          security_profile_name: "Contractors",
          profile_warnings: 2,
        }),
        makeUser({ id: "user-2", display_name: "Sam Lee", email: "sam@company.com" }),
      ],
      profiles: [{ id: "prof-1", name: "Contractors" }],
      profileWarnings: {
        "user-1": [
          {
            kind: "allow_list_empty",
            message:
              "The security profile 'Contractors' allows only listed servers, and none of them is still connected — every server is denied.",
          },
          {
            kind: "unresolvable_deny",
            message:
              "The security profile 'Contractors' denies tool 'wipe' on 'Ledger', which that server no longer offers — the entry has no effect.",
          },
        ],
      },
    });
    renderPage();
    await screen.findByText("Jordan Rivera");

    const cell = screen.getByText("Contractors");
    expect(cell).toBeInTheDocument();
    // Sam has no profile and no pill.
    expect(screen.getAllByText("None")).toHaveLength(1);
    const pill = screen.getByRole("button", { name: "2 security profile warnings" });
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();

    await user.hover(pill);
    const tooltip = await screen.findByRole("tooltip");
    await waitFor(() => expect(tooltip).toHaveTextContent("allows only listed servers"));
    expect(tooltip).toHaveTextContent("denies tool 'wipe' on 'Ledger'");
    expect(pill).toHaveAttribute("aria-describedby", tooltip.id);
    const warningCalls = fetchStub.mock.calls.filter(([u]) =>
      String(u).endsWith("/api/admin/users/user-1/profile-warnings")
    );
    expect(warningCalls).toHaveLength(1);

    await user.unhover(pill);
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });

  it("assigns a profile from the row menu through an inline band, then re-lists", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [makeUser({ security_profile_id: null, security_profile_name: null })],
      profiles: [
        { id: "prof-1", name: "Contractors" },
        { id: "prof-2", name: "Interns" },
      ],
    });
    renderPage();
    await screen.findByText("Jordan Rivera");

    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Security profile" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    const select = screen.getByLabelText("Security profile");
    expect(select).toHaveValue("");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.selectOptions(select, "prof-2");

    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save" }));
    });

    const put = fetchStub.mock.calls.find(
      ([u, init]) =>
        String(u).endsWith("/api/admin/users/user-1/security-profile") &&
        (init as RequestInit | undefined)?.method === "PUT"
    );
    expect(put).toBeDefined();
    expect(JSON.parse((put?.[1] as RequestInit).body as string)).toEqual({
      security_profile_id: "prof-2",
    });
    await waitFor(() =>
      expect(screen.queryByLabelText("Security profile")).not.toBeInTheDocument()
    );
    expect(await screen.findByText("Interns")).toBeInTheDocument();
  });

  it("removes a profile by choosing 'No profile'", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [makeUser({ security_profile_id: "prof-1", security_profile_name: "Contractors" })],
      profiles: [{ id: "prof-1", name: "Contractors" }],
    });
    renderPage();
    await screen.findByText("Jordan Rivera");
    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Security profile" }));
    await user.selectOptions(screen.getByLabelText("Security profile"), "");
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save" }));
    });
    const put = fetchStub.mock.calls.find(([u]) =>
      String(u).endsWith("/api/admin/users/user-1/security-profile")
    );
    expect(JSON.parse((put?.[1] as RequestInit).body as string)).toEqual({
      security_profile_id: null,
    });
    await waitFor(() => expect(screen.getByText("None")).toBeInTheDocument());
  });
});

describe("UsersPageInner — Advanced settings band and the Debug pill", () => {
  function debugPatches() {
    return fetchStub.mock.calls.filter(
      ([u, init]) =>
        String(u).endsWith("/debug") && (init as RequestInit | undefined)?.method === "PATCH"
    );
  }

  async function openAdvanced(user: ReturnType<typeof userEvent.setup>) {
    await screen.findByText("Jordan Rivera");
    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Advanced settings" }));
  }

  it("the row menu item opens an inline band (no dialog) with Show debug reflecting debug_enabled", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser({ debug_enabled: true })] });
    renderPage();
    await openAdvanced(user);

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Inline editor" })).toBeInTheDocument();
    expect(screen.getByLabelText("Show debug")).toBeChecked();
    expect(
      screen.getByText(/Lets this user see the raw model requests and responses/)
    ).toBeInTheDocument();
  });

  it("the toggle starts unchecked for a user without the grant", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await openAdvanced(user);
    expect(screen.getByLabelText("Show debug")).not.toBeChecked();
  });

  it("Save PATCHes {debug_enabled} through setUserDebug, re-lists, closes, and the pill appears", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await openAdvanced(user);
    expect(screen.queryByText("Debug")).not.toBeInTheDocument();

    await user.click(screen.getByLabelText("Show debug"));
    const listCallsBefore = fetchStub.mock.calls.filter(([u]) =>
      String(u).includes("/api/admin/users?")
    ).length;
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save" }));
    });

    const patches = debugPatches();
    expect(patches).toHaveLength(1);
    expect(String(patches[0][0])).toMatch(/\/api\/admin\/users\/user-1\/debug$/);
    expect(JSON.parse((patches[0][1] as RequestInit).body as string)).toEqual({
      debug_enabled: true,
    });
    await waitFor(() => expect(screen.queryByLabelText("Show debug")).not.toBeInTheDocument());
    expect(
      fetchStub.mock.calls.filter(([u]) => String(u).includes("/api/admin/users?")).length
    ).toBeGreaterThan(listCallsBefore);
    expect(await screen.findByText("Debug")).toBeInTheDocument();
  });

  it("Save with the value unchanged just closes, sending nothing", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser({ debug_enabled: true })] });
    renderPage();
    await openAdvanced(user);
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save" }));
    });
    expect(screen.queryByLabelText("Show debug")).not.toBeInTheDocument();
    expect(debugPatches()).toHaveLength(0);
  });

  it("Cancel discards the change: nothing is sent and the row keeps its value", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await openAdvanced(user);
    await user.click(screen.getByLabelText("Show debug"));
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(screen.queryByLabelText("Show debug")).not.toBeInTheDocument();
    expect(debugPatches()).toHaveLength(0);
    expect(screen.queryByText("Debug")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Advanced settings" }));
    expect(screen.getByLabelText("Show debug")).not.toBeChecked();
  });

  it("a refusal (409) shows inline in the band, which stays open", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [makeUser()],
      onSetDebug: () =>
        jsonResponse(
          {
            detail:
              "Cannot change the dev-auth-bypass seed user's debug access while DEV_AUTH_BYPASS is off for this backend.",
          },
          409
        ),
    });
    renderPage();
    await openAdvanced(user);
    await user.click(screen.getByLabelText("Show debug"));
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save" }));
    });

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Cannot change the dev-auth-bypass seed user's debug access"
    );
    expect(screen.getByLabelText("Show debug")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("is offered on the signed-in admin's own row too (not protected like Change role)", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser({ role: "admin" })], meId: "user-1" });
    renderPage();
    await screen.findByText("Jordan Rivera");
    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    expectMenuItemEnabled(screen.getByRole("menuitem", { name: "Advanced settings" }));
  });

  it("the Debug pill shows only on rows holding the grant", async () => {
    routeFetch({
      users: [
        makeUser({ id: "user-1", display_name: "Granted Person", debug_enabled: true }),
        makeUser({
          id: "user-2",
          email: "other@company.com",
          display_name: "Plain Person",
          debug_enabled: false,
        }),
      ],
    });
    renderPage();
    await screen.findByText("Plain Person");
    expect(document.querySelector('[data-agent-id="user-debug-pill-user-1"]')).not.toBeNull();
    expect(document.querySelector('[data-agent-id="user-debug-pill-user-2"]')).toBeNull();
    expect(screen.getAllByText("Debug")).toHaveLength(1);
  });
});

describe("UsersPageInner - usage visibility and This month", () => {
  function usagePatches() {
    return fetchStub.mock.calls.filter(
      ([u, init]) =>
        String(u).endsWith("/usage-visibility") &&
        (init as RequestInit | undefined)?.method === "PATCH"
    );
  }

  async function openAdvanced(user: ReturnType<typeof userEvent.setup>) {
    await screen.findByText("Jordan Rivera");
    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Advanced settings" }));
  }

  const usageBox = (name: "Model" | "Tokens" | "Cost") =>
    within(screen.getByRole("group", { name: "Show usage" })).getByRole("checkbox", {
      name,
    }) as HTMLInputElement;

  it("the Advanced band offers Model, Tokens and Cost checkboxes, reflecting the user's boxes", async () => {
    const user = userEvent.setup();
    routeFetch({
      users: [makeUser({ usage: { model: false, tokens: true, cost: true } })],
    });
    renderPage();
    await openAdvanced(user);

    const group = screen.getByRole("group", { name: "Show usage" });
    expect(
      within(group)
        .getAllByRole("checkbox")
        .map((c) => (c as HTMLInputElement).labels?.[0]?.textContent)
    ).toEqual(["Model", "Tokens", "Cost"]);
    expect(usageBox("Model").checked).toBe(false);
    expect(usageBox("Tokens").checked).toBe(true);
    expect(usageBox("Cost").checked).toBe(true);
    expect(screen.getByText(/A user with Show debug always sees all three/)).toBeInTheDocument();
  });

  it("Save PATCHes the three boxes and re-lists; unchanged boxes send nothing", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await openAdvanced(user);
    // Any combination is valid: Cost without Tokens.
    await user.click(usageBox("Model"));
    await user.click(usageBox("Cost"));
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save" }));
    });

    const patches = usagePatches();
    expect(patches).toHaveLength(1);
    expect(String(patches[0][0])).toMatch(/\/api\/admin\/users\/user-1\/usage-visibility$/);
    expect(JSON.parse((patches[0][1] as RequestInit).body as string)).toEqual({
      model: true,
      tokens: false,
      cost: true,
    });
    await waitFor(() => expect(screen.queryByRole("group", { name: "Show usage" })).toBeNull());

    // reopening: it holds the new boxes, and saving them unchanged sends nothing
    await user.click(screen.getByRole("button", { name: "Actions for Jordan Rivera" }));
    await user.click(screen.getByRole("menuitem", { name: "Advanced settings" }));
    expect(usageBox("Model").checked).toBe(true);
    expect(usageBox("Tokens").checked).toBe(false);
    expect(usageBox("Cost").checked).toBe(true);
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save" }));
    });
    expect(usagePatches()).toHaveLength(1);
  });

  it("a refusal shows inline and keeps the band open", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    const base = fetchStub.getMockImplementation() as (
      u: string,
      i?: RequestInit
    ) => Promise<Response>;
    fetchStub.mockImplementation((u: string, i?: RequestInit) =>
      String(u).endsWith("/usage-visibility")
        ? Promise.resolve(jsonResponse({ detail: "Cannot change this user." }, 409))
        : base(u, i)
    );
    renderPage();
    await openAdvanced(user);
    await user.click(usageBox("Tokens"));
    await act(async () => {
      await user.click(screen.getByRole("button", { name: "Save" }));
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("Cannot change this user.");
    expect(screen.getByRole("group", { name: "Show usage" })).toBeInTheDocument();
  });

  it("shows this month's tokens and estimated cost per user, with a partial marker", async () => {
    routeFetch({
      users: [
        makeUser({ month_tokens: 38_000, month_cost_usd: "0.21000000" }),
        makeUser({
          id: "user-2",
          email: "b@company.com",
          display_name: "Partial Person",
          month_tokens: 1200,
          month_cost_usd: "12.3456",
          month_cost_partial: true,
        }),
        makeUser({ id: "user-3", email: "c@company.com", display_name: "Idle Person" }),
      ],
    });
    renderPage();
    await screen.findByText("Partial Person");
    const rows = screen.getAllByRole("row");
    const jordan = rows.find((r) => within(r).queryByText("Jordan Rivera")) as HTMLElement;
    const partial = rows.find((r) => within(r).queryByText("Partial Person")) as HTMLElement;
    expect(within(jordan).getByText("38k")).toBeInTheDocument();
    expect(within(jordan).getByText("≈ $0.210")).toBeInTheDocument();
    expect(within(partial).getByText("1.2k")).toBeInTheDocument();
    expect(within(partial).getByText("≈ $12.35 (partial)")).toBeInTheDocument();
  });

  it("sorts server-side by this month's cost or tokens, toggling direction", async () => {
    const user = userEvent.setup();
    routeFetch({ users: [makeUser()] });
    renderPage();
    await screen.findByText("Jordan Rivera");
    const listUrls = () =>
      fetchStub.mock.calls.map(([u]) => String(u)).filter((u) => u.includes("/api/admin/users?"));
    expect(listUrls().at(-1)).not.toContain("sort=");

    await user.click(screen.getByRole("button", { name: /Cost this month/ }));
    await waitFor(() => expect(listUrls().at(-1)).toContain("sort=month_cost"));
    expect(listUrls().at(-1)).toContain("order=desc");
    expect(screen.getByRole("columnheader", { name: /Cost this month/ })).toHaveAttribute(
      "aria-sort",
      "descending"
    );

    await user.click(screen.getByRole("button", { name: /Cost this month/ }));
    await waitFor(() => expect(listUrls().at(-1)).toContain("order=asc"));

    await user.click(screen.getByRole("button", { name: /Tokens this month/ }));
    await waitFor(() => expect(listUrls().at(-1)).toContain("sort=month_tokens"));
    expect(listUrls().at(-1)).toContain("order=desc");
  });
});
