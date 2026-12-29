/**
 * Sociable tests for SignOutButton.
 *
 * External seams mocked:
 *   - next/navigation   (useRouter) — browser navigation seam.
 *   - react-oidc-context (useAuth)  — IdP session seam.
 *   - fetch             — the real `useClient()`/`nativeLogout()` call
 *                          (sign-out now revokes
 *                          the server-side bearer session).
 *
 * Real collaborators: AuthProvider (clearToken), useClient (nativeLogout),
 * SignOutButton logic.
 *
 * Three paths under test:
 *   1. Dev-bypass token    — clearToken() + router.push("/admin/login"), NO
 *      nativeLogout call (the "dev" literal isn't a real session id).
 *   2. Real token, no OIDC — nativeLogout() + clearToken() + router.push.
 *   3. OIDC path           — nativeLogout() + clearToken() + oidcAuth.signoutRedirect().
 */
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";

// ── Mock next/navigation ──────────────────────────────────────────────────────
const mockPush = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: mockPush })),
}));

// ── Mock fetch — the seam useClient()'s nativeLogout() call goes through ──────
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// ── Mock react-oidc-context ───────────────────────────────────────────────────
const mockSignoutRedirect = vi.fn().mockResolvedValue(undefined);
let mockIsAuthenticated = false;

vi.mock("react-oidc-context", () => ({
  useAuth: vi.fn(() => ({
    isAuthenticated: mockIsAuthenticated,
    signoutRedirect: mockSignoutRedirect,
  })),
}));

// ── Mock lib/oidc — control isOidcEnabled without fetching tenant config ──────
let mockIsOidcEnabled = false;

vi.mock("@/lib/oidc", () => ({
  useIsOidcEnabled: vi.fn(() => mockIsOidcEnabled),
  useOidcAuth: vi.fn(() => ({
    isAuthenticated: mockIsAuthenticated,
    signoutRedirect: mockSignoutRedirect,
  })),
}));

// Import after mocks so vi.mock hoisting applies.
import { SignOutButton } from "./SignOutButton";

function renderButton(storageToken?: string) {
  if (storageToken !== undefined) {
    localStorage.setItem("collhive_token", storageToken);
  } else {
    localStorage.removeItem("collhive_token");
  }
  return render(
    <AuthProvider>
      <SignOutButton collapsed={false} />
    </AuthProvider>
  );
}

describe("SignOutButton", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
    mockSignoutRedirect.mockClear();
    mockIsOidcEnabled = false;
    mockIsAuthenticated = false;
    fetchStub.mockReset();
    fetchStub.mockResolvedValue(
      new Response(JSON.stringify({ idp_logout_url: null }), { status: 200 })
    );
  });

  describe("installed app", () => {
    it("deletes every cache the service worker made before leaving, on either path", async () => {
      const names = new Set(["collhive-app-abc", "collhive-app-old"]);
      vi.stubGlobal("caches", {
        keys: async () => [...names],
        delete: async (n: string) => names.delete(n),
      });
      try {
        renderButton("dev");
        await act(async () => {
          await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
        });
        expect(names.size).toBe(0);
        expect(mockPush).toHaveBeenCalledWith("/admin/login");
      } finally {
        vi.unstubAllGlobals();
        // The module-level fetch stub is one of the globals just restored.
        vi.stubGlobal("fetch", fetchStub);
      }
    });
  });

  describe("dev / no-OIDC path", () => {
    it("calls clearToken and navigates to /admin/login when token is dev-bypass sentinel, WITHOUT revoking a server session", async () => {
      mockIsOidcEnabled = false;
      renderButton("dev");

      await act(async () => {
        await userEvent.click(screen.getByRole("button", { name: "Sign out" }));
      });

      // Token cleared
      expect(localStorage.getItem("collhive_token")).toBeNull();
      // Navigated locally
      expect(mockPush).toHaveBeenCalledWith("/admin/login");
      // No IdP call
      expect(mockSignoutRedirect).not.toHaveBeenCalled();
      // The dev-bypass literal isn't a real session id — never sent to
      // POST /api/auth/native/logout.
      expect(fetchStub).not.toHaveBeenCalled();
    });

    it("revokes the server-side session, calls clearToken, and navigates to /admin/login when OIDC is not enabled", async () => {
      mockIsOidcEnabled = false;
      mockIsAuthenticated = false;
      renderButton("some-real-token");

      await userEvent.click(screen.getByRole("button", { name: "Sign out" }));

      // client.nativeLogout() awaits a real (mocked) fetch round-trip
      // before clearToken()/navigation run — wait for the LAST side
      // effect in this path (the navigation) rather than asserting
      // immediately after the click, which can race ahead of that await.
      await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/admin/login"));

      expect(fetchStub).toHaveBeenCalledWith(
        expect.stringContaining("/api/auth/native/logout"),
        expect.objectContaining({
          method: "POST",
          headers: expect.objectContaining({ Authorization: "Bearer some-real-token" }),
        })
      );
      expect(localStorage.getItem("collhive_token")).toBeNull();
      expect(mockSignoutRedirect).not.toHaveBeenCalled();
    });

    it("still signs out locally when revoking the server-side session fails (best-effort)", async () => {
      mockIsOidcEnabled = false;
      fetchStub.mockRejectedValue(new Error("network down"));
      renderButton("some-real-token");

      await userEvent.click(screen.getByRole("button", { name: "Sign out" }));

      await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/admin/login"));
      expect(localStorage.getItem("collhive_token")).toBeNull();
    });
  });

  describe("OIDC path", () => {
    it("revokes the server-side session, calls clearToken, and signoutRedirect when OIDC is enabled and user is authenticated", async () => {
      mockIsOidcEnabled = true;
      mockIsAuthenticated = true;
      renderButton("oidc-access-token");

      await userEvent.click(screen.getByRole("button", { name: "Sign out" }));

      // The LAST side effect in this path is the RP-initiated OIDC
      // logout call — wait for it rather than asserting immediately.
      await waitFor(() => expect(mockSignoutRedirect).toHaveBeenCalledOnce());

      expect(fetchStub).toHaveBeenCalledWith(
        expect.stringContaining("/api/auth/native/logout"),
        expect.objectContaining({ method: "POST" })
      );
      // Token cleared
      expect(localStorage.getItem("collhive_token")).toBeNull();
      // No local push (OIDC redirect handles navigation)
      expect(mockPush).not.toHaveBeenCalled();
    });
  });

  describe("collapse behavior", () => {
    it("shows label when not collapsed", () => {
      render(
        <AuthProvider>
          <SignOutButton collapsed={false} />
        </AuthProvider>
      );
      expect(screen.getByText("Sign out")).toBeInTheDocument();
    });

    it("hides label when collapsed", () => {
      render(
        <AuthProvider>
          <SignOutButton collapsed={true} />
        </AuthProvider>
      );
      expect(screen.queryByText("Sign out")).not.toBeInTheDocument();
      // Icon button still accessible via aria-label
      expect(screen.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
    });
  });
});
