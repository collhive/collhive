/**
 * Tests for LoginClient — the client wrapper around LoginScreen for the employee web app's /login page.
 *
 * Sociable strategy: renders the real LoginClient + the real LoginScreen underneath.
 * External seams stubbed: window.location (browser API) and fetch (local login network call).
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import LoginClient from "./LoginClient";

const fetchStub = vi.hoisted(() => {
  const stub = vi.fn();
  vi.stubGlobal("fetch", stub);
  return stub;
});

describe("LoginClient", () => {
  beforeEach(() => {
    fetchStub.mockReset();
  });

  // ── SSO button ────────────────────────────────────────────────────────────

  it("renders the SSO button when authSources is oidc", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="oidc"
        oidcConfigured={true}
      />
    );
    expect(screen.getByRole("button", { name: "Sign in with SSO" })).toBeInTheDocument();
  });

  it("hides the SSO button when authSources is local", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="local"
        oidcConfigured={true}
      />
    );
    expect(screen.queryByRole("button", { name: "Sign in with SSO" })).not.toBeInTheDocument();
  });

  it("shows both the SSO button and the local form when authSources is both", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="both"
        oidcConfigured={true}
      />
    );
    expect(screen.getByRole("button", { name: "Sign in with SSO" })).toBeInTheDocument();
    expect(screen.getByLabelText("Email")).toBeInTheDocument();
  });

  // authSources alone
  // says the TENANT accepts SSO, not that the IdP is actually configured
  // (issuer + client_id both set) — GET /api/tenant/config's own `oidc`
  // field is null until both are. Before this fix, LoginClient derived
  // `oidcEnabled` from `authSources` alone, so this exact state rendered a
  // "Sign in with SSO" button that could only ever bounce to
  // ?error=oidc_not_configured (the admin login page's `useIsOidcEnabled`
  // already folded this same `oidc !== null` signal in).
  it("hides the SSO button when authSources is oidc but OIDC is not yet configured", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="oidc"
        oidcConfigured={false}
      />
    );
    expect(screen.queryByRole("button", { name: "Sign in with SSO" })).not.toBeInTheDocument();
  });

  it("hides the SSO button when authSources is both but OIDC is not yet configured", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="both"
        oidcConfigured={false}
      />
    );
    expect(screen.queryByRole("button", { name: "Sign in with SSO" })).not.toBeInTheDocument();
    // the local form must still render — 'both' with no OIDC config must
    // never leave the page with NO sign-in affordance at all.
    expect(screen.getByLabelText("Email")).toBeInTheDocument();
  });

  it("navigates to /api/auth/web/login on SSO click", async () => {
    const assignSpy = vi.fn();
    Object.defineProperty(window, "location", {
      value: { href: "" },
      writable: true,
    });
    Object.defineProperty(window.location, "href", {
      set: assignSpy,
      get: () => "",
      configurable: true,
    });

    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="oidc"
        oidcConfigured={true}
      />
    );
    await userEvent.click(screen.getByRole("button", { name: "Sign in with SSO" }));
    expect(assignSpy).toHaveBeenCalledWith("/api/auth/web/login");
  });

  // ── Local login form ────────────────────────────────────

  it("renders the local email/password form when authSources is local", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="local"
        oidcConfigured={true}
      />
    );
    expect(screen.getByLabelText("Email")).toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
  });

  it("hides the local form when authSources is oidc", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="oidc"
        oidcConfigured={true}
      />
    );
    expect(screen.queryByLabelText("Email")).not.toBeInTheDocument();
  });

  it("posts to /api/auth/local/login with cookie transport and redirects on success", async () => {
    fetchStub.mockResolvedValue(
      new Response(JSON.stringify({ transport: "cookie" }), { status: 200 })
    );
    const assignSpy = vi.fn();
    Object.defineProperty(window, "location", { value: { href: "" }, writable: true });
    Object.defineProperty(window.location, "href", {
      set: assignSpy,
      get: () => "",
      configurable: true,
    });

    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="local"
        oidcConfigured={true}
      />
    );
    await userEvent.type(screen.getByLabelText("Email"), "admin@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "correct-horse-battery");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(fetchStub).toHaveBeenCalledWith(
      "/api/auth/local/login",
      expect.objectContaining({
        method: "POST",
        credentials: "include",
        body: JSON.stringify({
          email: "admin@example.com",
          password: "correct-horse-battery",
          transport: "cookie",
        }),
      })
    );
    expect(assignSpy).toHaveBeenCalledWith("/");
  });

  it("shows the server's error detail on a failed local login", async () => {
    fetchStub.mockResolvedValue(
      new Response(JSON.stringify({ detail: "Invalid email or password" }), { status: 401 })
    );

    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="local"
        oidcConfigured={true}
      />
    );
    await userEvent.type(screen.getByLabelText("Email"), "admin@example.com");
    await userEvent.type(screen.getByLabelText("Password"), "wrong");
    await userEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByText("Invalid email or password")).toBeInTheDocument();
  });

  // ── Dev section ───────────────────────────────────────────────────────────

  it("hides dev button when devEnabled is false", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="oidc"
        oidcConfigured={true}
      />
    );
    expect(screen.queryByRole("button", { name: "Sign in as dev admin" })).not.toBeInTheDocument();
  });

  it("shows dev button when devEnabled is true", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={true}
        error={null}
        authSources="oidc"
        oidcConfigured={true}
      />
    );
    expect(screen.getByRole("button", { name: "Sign in as dev admin" })).toBeInTheDocument();
  });

  it("navigates to /api/auth/web/dev-login on dev button click", async () => {
    const assignSpy = vi.fn();
    Object.defineProperty(window, "location", {
      value: { href: "" },
      writable: true,
    });
    Object.defineProperty(window.location, "href", {
      set: assignSpy,
      get: () => "",
      configurable: true,
    });

    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={true}
        error={null}
        authSources="oidc"
        oidcConfigured={true}
      />
    );
    await userEvent.click(screen.getByRole("button", { name: "Sign in as dev admin" }));
    expect(assignSpy).toHaveBeenCalledWith("/api/auth/web/dev-login");
  });

  // ── Workspace controls ────────────────────────────────────────────────────

  it("does not render a change-workspace button (the web app is same-origin)", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="oidc"
        oidcConfigured={true}
      />
    );
    expect(
      screen.queryByRole("button", { name: "Use a different workspace" })
    ).not.toBeInTheDocument();
  });

  // ── Error message mapping (coverage) ─────────────────────────────────

  it("renders no error box when error is null", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        error={null}
        authSources="oidc"
        oidcConfigured={true}
      />
    );
    // The oidc_not_configured message should not appear
    expect(screen.queryByText(/SSO isn't configured/)).not.toBeInTheDocument();
  });

  it("renders the oidc_not_configured friendly message", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        authSources="oidc"
        oidcConfigured={true}
        error="SSO isn't configured for this workspace yet — an admin can set it under Branding → Identity Provider."
      />
    );
    expect(
      screen.getByText(
        "SSO isn't configured for this workspace yet — an admin can set it under Branding → Identity Provider."
      )
    ).toBeInTheDocument();
  });

  it("renders the oidc_unavailable friendly message", () => {
    render(
      <LoginClient
        appDisplayName="Acme"
        devEnabled={false}
        authSources="oidc"
        oidcConfigured={true}
        error="SSO is temporarily unavailable — please try again in a moment or contact your administrator."
      />
    );
    expect(
      screen.getByText(
        "SSO is temporarily unavailable — please try again in a moment or contact your administrator."
      )
    ).toBeInTheDocument();
  });
});
