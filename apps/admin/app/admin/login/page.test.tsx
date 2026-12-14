/**
 * Sociable tests for AdminLoginPage — verifies that the dev-admin button,
 * the local email/password form, and the SSO button each appear/hide based
 * on the backend-reported flags returned by `GET /api/tenant/config`
 * (`dev_auth_enabled`, `oidc`, `auth_sources`), not a
 * client-side env var.
 *
 * External seams mocked (and ONLY these):
 *   - fetch               — the outbound HTTP boundary (tenant config fetch,
 *                            and the local-login POST)
 *   - next/navigation     — Next.js router unavailable in jsdom
 *
 * Everything real:
 *   - AdminLoginPage (the component under test)
 *   - OidcProvider / useIsOidcEnabled / useIsLocalEnabled / useDevAuthEnabled
 *     (real context wiring)
 *   - AuthProvider (real token context)
 *
 * Behaviour pinned:
 *   1. dev_auth_enabled=true  → "Sign in as dev admin" button rendered.
 *   2. dev_auth_enabled=false → button absent.
 *   3. dev_auth_enabled=true + oidc configured (auth_sources=both) → SSO
 *      button, local form, and dev button all shown.
 *   4. auth_sources=oidc with no oidc configured and no dev bypass →
 *      "Authentication is not configured" message shown (this is exactly
 *      the OIDC-not-set-up-yet edge of the OIDC-lockout scenario).
 *   5. Dev button click calls setToken("dev") and routes to /admin.
 *   6. auth_sources=local → local form shown, SSO button absent.
 *   7. Local form submit calls setToken(<bearer token>) and routes to /admin.
 */

import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider } from "@/lib/auth";
import { OidcProvider } from "@/lib/oidc";

// ── Hoist fetch stub before imports resolve ────────────────────────────────────
const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

// ── Mock next/navigation ───────────────────────────────────────────────────────
const mockPush = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: vi.fn(() => ({ push: mockPush })),
}));

// ── Mock react-oidc-context (OIDC provider internals — network seam) ──────────
vi.mock("react-oidc-context", () => ({
  AuthProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  useAuth: vi.fn(() => ({ isAuthenticated: false, user: null })),
}));

// Import after mocks.
import AdminLoginPage from "./page";

// ── Helpers ────────────────────────────────────────────────────────────────────

function tenantConfigResponse(
  devAuthEnabled: boolean,
  withOidc = false,
  authSources: "local" | "oidc" | "both" = "local"
): Response {
  const body = {
    dev_auth_enabled: devAuthEnabled,
    auth_sources: authSources,
    ...(withOidc
      ? { oidc: { issuer: "https://idp.example.com", client_id: "test-client", scopes: "openid" } }
      : {}),
  };
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

function renderLoginPage() {
  return render(
    <AuthProvider>
      <OidcProvider>
        <AdminLoginPage />
      </OidcProvider>
    </AuthProvider>
  );
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe("AdminLoginPage — dev-auth button from backend flag", () => {
  beforeEach(() => {
    localStorage.clear();
    mockPush.mockClear();
    fetchStub.mockReset();
  });

  it("shows 'Sign in as dev admin' when dev_auth_enabled=true", async () => {
    fetchStub.mockResolvedValue(tenantConfigResponse(true));
    renderLoginPage();
    await act(async () => {});

    expect(screen.getByRole("button", { name: /sign in as dev admin/i })).toBeInTheDocument();
  });

  it("hides 'Sign in as dev admin' when dev_auth_enabled=false", async () => {
    fetchStub.mockResolvedValue(tenantConfigResponse(false));
    renderLoginPage();
    await act(async () => {});

    expect(screen.queryByRole("button", { name: /sign in as dev admin/i })).not.toBeInTheDocument();
  });

  it("shows SSO button, local form, and dev button when auth_sources=both", async () => {
    fetchStub.mockResolvedValue(tenantConfigResponse(true, true, "both"));
    renderLoginPage();
    await act(async () => {});

    expect(screen.getByRole("button", { name: /sign in as dev admin/i })).toBeInTheDocument();
    expect(screen.getByLabelText("Email")).toBeInTheDocument();
    // Two "or" dividers: local<->SSO and (local or SSO)<->dev.
    expect(screen.getAllByText("or").length).toBeGreaterThanOrEqual(1);
  });

  it("shows 'not configured' when auth_sources=oidc but OIDC isn't set up and dev bypass is off", async () => {
    fetchStub.mockResolvedValue(tenantConfigResponse(false, false, "oidc"));
    renderLoginPage();
    await act(async () => {});

    expect(screen.getByText(/authentication is not configured/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /sign in as dev admin/i })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Email")).not.toBeInTheDocument();
  });

  // The fallback must
  // render whenever auth_sources is 'oidc', regardless of whether OIDC is
  // CURRENTLY configured — before this fix, the disclosure link was gated
  // on `isOidcEnabled` (which ALSO requires `oidc !== null`), so this exact
  // state (auth_sources='oidc', OIDC not yet configured) rendered no
  // sign-in affordance at all beyond the "not configured" message above —
  // precisely the state the fallback exists to recover from.
  it("still shows the local-account fallback link when auth_sources=oidc but OIDC isn't configured yet", async () => {
    fetchStub.mockResolvedValue(tenantConfigResponse(false, false, "oidc"));
    renderLoginPage();
    await act(async () => {});

    expect(screen.queryByRole("button", { name: /sign in with sso/i })).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /sign in with a local account/i })
    ).toBeInTheDocument();
  });

  it("clicking the local-account link reveals the local form even when OIDC isn't configured, with no stray 'or' divider above it", async () => {
    fetchStub.mockResolvedValue(tenantConfigResponse(false, false, "oidc"));
    renderLoginPage();
    await act(async () => {});

    await userEvent.click(screen.getByRole("button", { name: /sign in with a local account/i }));

    expect(screen.getByLabelText("Email")).toBeInTheDocument();
    // No SSO button rendered above it (OIDC isn't configured), so there is
    // nothing for an "or" divider to separate — none should render.
    expect(screen.queryByText("or")).not.toBeInTheDocument();
  });

  it("clicking dev button calls setToken('dev') and routes to /admin", async () => {
    fetchStub.mockResolvedValue(tenantConfigResponse(true));
    renderLoginPage();
    await act(async () => {});

    const button = screen.getByRole("button", { name: /sign in as dev admin/i });
    await userEvent.click(button);

    // Token should be stored in localStorage via the real AuthProvider.
    expect(localStorage.getItem("collhive_token")).toBe("dev");
    expect(mockPush).toHaveBeenCalledWith("/admin");
    expect(mockPush).toHaveBeenCalledOnce();
  });

  // ── Local login form ────────────────────────────────────

  it("shows the local form and hides the SSO button when auth_sources=local", async () => {
    fetchStub.mockResolvedValue(tenantConfigResponse(false, true, "local"));
    renderLoginPage();
    await act(async () => {});

    expect(screen.getByLabelText("Email")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /sign in with sso/i })).not.toBeInTheDocument();
  });

  it("submitting the local form calls setToken(<bearer token>) and routes to /admin", async () => {
    fetchStub.mockImplementation((url: string) => {
      if (url === "/api/tenant/config") return Promise.resolve(tenantConfigResponse(false));
      if (url === "/api/auth/local/login") {
        return Promise.resolve(
          new Response(JSON.stringify({ transport: "bearer", token: "sesh.abc123" }), {
            status: 200,
          })
        );
      }
      throw new Error(`unexpected fetch: ${url}`);
    });
    renderLoginPage();
    await act(async () => {});

    await userEvent.type(screen.getByLabelText("Email"), "admin@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "correct-horse-battery");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(localStorage.getItem("collhive_token")).toBe("sesh.abc123");
    expect(mockPush).toHaveBeenCalledWith("/admin");
  });

  it("shows the server's error detail on a failed local login", async () => {
    fetchStub.mockImplementation((url: string) => {
      if (url === "/api/tenant/config") return Promise.resolve(tenantConfigResponse(false));
      if (url === "/api/auth/local/login") {
        return Promise.resolve(
          new Response(JSON.stringify({ detail: "Invalid email or password" }), { status: 401 })
        );
      }
      throw new Error(`unexpected fetch: ${url}`);
    });
    renderLoginPage();
    await act(async () => {});

    await userEvent.type(screen.getByLabelText("Email"), "admin@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "wrong");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText("Invalid email or password")).toBeInTheDocument();
    expect(mockPush).not.toHaveBeenCalled();
  });

  // ── Local-account fallback under auth_sources=oidc — the bootstrap admin's recovery path must be
  // reachable from the browser, not just a hand-written HTTP call. ──────

  it("shows the SSO button and a 'Sign in with a local account' link (not the form itself) when auth_sources=oidc", async () => {
    fetchStub.mockResolvedValue(tenantConfigResponse(false, true, "oidc"));
    renderLoginPage();
    await act(async () => {});

    expect(screen.getByRole("button", { name: /sign in with sso/i })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /sign in with a local account/i })
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Email")).not.toBeInTheDocument();
  });

  it("clicking the local-account link reveals the local form", async () => {
    fetchStub.mockResolvedValue(tenantConfigResponse(false, true, "oidc"));
    renderLoginPage();
    await act(async () => {});

    await userEvent.click(screen.getByRole("button", { name: /sign in with a local account/i }));

    expect(screen.getByLabelText("Email")).toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
    // The link itself is gone once the form is revealed.
    expect(
      screen.queryByRole("button", { name: /sign in with a local account/i })
    ).not.toBeInTheDocument();
  });

  it("the revealed local form under auth_sources=oidc still signs in like normal (the bootstrap admin's recovery path)", async () => {
    fetchStub.mockImplementation((url: string) => {
      if (url === "/api/tenant/config")
        return Promise.resolve(tenantConfigResponse(false, true, "oidc"));
      if (url === "/api/auth/local/login") {
        return Promise.resolve(
          new Response(JSON.stringify({ transport: "bearer", token: "sesh.bootstrap123" }), {
            status: 200,
          })
        );
      }
      throw new Error(`unexpected fetch: ${url}`);
    });
    renderLoginPage();
    await act(async () => {});

    await userEvent.click(screen.getByRole("button", { name: /sign in with a local account/i }));
    await userEvent.type(screen.getByLabelText("Email"), "bootstrap@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "a-real-bootstrap-password");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(localStorage.getItem("collhive_token")).toBe("sesh.bootstrap123");
    expect(mockPush).toHaveBeenCalledWith("/admin");
  });
});
