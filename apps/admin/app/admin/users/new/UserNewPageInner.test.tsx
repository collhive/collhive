/**
 * Sociable tests for UserNewPageInner — `/admin/users/new`
 * (migrated off `CreateUserModal` onto its own route).
 *
 * Cluster: UserNewPageInner → useClient (real) → fetch (seam).
 * External seams mocked: fetch, next/navigation. sessionStorage is real
 * jsdom storage — this test reads back what the page actually wrote.
 *
 * Behaviour verified:
 *   1. The role select offers exactly User (default) and Admin — the fixed
 *      enum; no roles list is fetched.
 *   2. Validation: submitting with empty email/display name shows an
 *      inline error and does not call POST /api/admin/users.
 *   3. Success: creates the user, stashes {userId, link, email} under
 *      the PENDING_REVEAL_KEY in sessionStorage (never a URL param), and
 *      navigates to exactly /admin/users — no `?created=`.
 *   4. Cancel navigates to /admin/users without creating anything.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { UserNewPageInner } from "./UserNewPageInner";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

const router = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => router,
}));

process.env.NEXT_PUBLIC_API_URL = "http://localhost:8000";

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function routeFetch(opts: { onCreate?: () => Response } = {}) {
  fetchStub.mockImplementation((url: string, init?: RequestInit) => {
    const method = (init?.method ?? "GET").toUpperCase();
    if (typeof url !== "string") return Promise.resolve(jsonResponse([]));
    if (url.includes("/api/admin/roles")) {
      throw new Error(`unexpected request to the removed roles API: ${method} ${url}`);
    }
    if (url.includes("/api/admin/users") && method === "POST") {
      return Promise.resolve(
        opts.onCreate
          ? opts.onCreate()
          : jsonResponse(
              {
                user: {
                  id: "user-2",
                  email: "new@company.com",
                  display_name: "New Person",
                  role: "admin",
                  auth_source: "local",
                  active: true,
                  is_bootstrap_admin: false,
                  created_at: "2026-08-31T00:00:00Z",
                  last_login_at: null,
                  last_seen_at: null,
                },
                setup_link: "https://collhive.example.com/setup/xyz789",
              },
              201
            )
      );
    }
    return Promise.resolve(jsonResponse({}));
  });
}

function Wrapper({ children }: { children: ReactNode }) {
  return <AuthProvider>{children}</AuthProvider>;
}

function renderPage() {
  localStorage.setItem("collhive_token", "test-token");
  return render(
    <Wrapper>
      <UserNewPageInner />
    </Wrapper>
  );
}

beforeEach(() => {
  fetchStub.mockReset();
  router.push.mockReset();
  localStorage.clear();
  sessionStorage.clear();
});

describe("UserNewPageInner", () => {
  it("offers exactly User (the default) and Admin in the role select", async () => {
    routeFetch();
    renderPage();
    const select = (await screen.findByLabelText("Role")) as HTMLSelectElement;
    expect(select.value).toBe("user");
    expect(Array.from(select.options).map((o) => [o.value, o.textContent])).toEqual([
      ["user", "User"],
      ["admin", "Admin"],
    ]);
  });

  it("shows a validation error and does not POST when email/display name are empty", async () => {
    routeFetch();
    renderPage();
    await screen.findByLabelText("Role");

    fetchStub.mockClear();
    fireEvent.click(screen.getByRole("button", { name: /Create user/i }));

    expect(await screen.findByText(/Email and display name are both required/)).toBeInTheDocument();
    expect(
      fetchStub.mock.calls.some(
        (c) =>
          typeof c[0] === "string" &&
          c[0].includes("/api/admin/users") &&
          (c[1]?.method ?? "GET").toUpperCase() === "POST"
      )
    ).toBe(false);
  });

  it("creates the user with the chosen role, stashes the pending reveal in sessionStorage, and navigates to /admin/users", async () => {
    routeFetch();
    renderPage();
    await screen.findByLabelText("Role");

    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "new@company.com" } });
    fireEvent.change(screen.getByLabelText("Display name"), { target: { value: "New Person" } });
    fireEvent.change(screen.getByLabelText("Role"), { target: { value: "admin" } });
    fireEvent.click(screen.getByRole("button", { name: /Create user/i }));

    // Exactly a plain /admin/users — no `?created=<id>`: the
    // sessionStorage handoff below is the only carrier.
    await waitFor(() => expect(router.push).toHaveBeenCalledTimes(1));
    expect(router.push.mock.calls[0]).toEqual(["/admin/users"]);
    const post = fetchStub.mock.calls.find(
      (c) =>
        typeof c[0] === "string" &&
        c[0].includes("/api/admin/users") &&
        (c[1]?.method ?? "GET").toUpperCase() === "POST"
    );
    expect(JSON.parse(post?.[1]?.body as string)).toEqual({
      email: "new@company.com",
      display_name: "New Person",
      role: "admin",
    });

    const stashed = sessionStorage.getItem("collhive_admin_users_pending_reveal");
    expect(stashed).toBeTruthy();
    expect(JSON.parse(stashed as string)).toEqual({
      userId: "user-2",
      link: "https://collhive.example.com/setup/xyz789",
      email: "new@company.com",
    });
  });

  it("Cancel navigates to /admin/users without creating anything", async () => {
    routeFetch();
    renderPage();
    await screen.findByLabelText("Role");

    fetchStub.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(router.push).toHaveBeenCalledWith("/admin/users");
    expect(fetchStub.mock.calls.some((c) => (c[1]?.method ?? "GET").toUpperCase() === "POST")).toBe(
      false
    );
  });
});
